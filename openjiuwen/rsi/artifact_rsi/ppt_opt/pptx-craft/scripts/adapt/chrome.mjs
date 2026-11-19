/**
 * A2：从模板包的源 .pptx 造**多页原生母版**（每个页面角色一页）；以及按页渲染 PNG。
 *
 * 元素定位不依赖上游 id：模板包的 `source_element_id`（`root-N`）不是 spTree 下标
 * （实测 p8 maxRoot 54 vs 引擎 59 元素），但 `fixed: true` 元素按 bbox ±2px 匹配实测 100% 命中。
 * 落盘后重新打开产物复核，不达标逐级降级 —— 绝不静默产出错的铬层。
 *
 * 为什么是多页：预置的 5 件套是「单页母版 + pageCount: 1」，建壳时封面/尾页走
 * `addBlankSlide`，由 main agent 自己设计。自定义模板的书挡页是「底 + 全画布实景图 +
 * 渐变遮罩」三层叠加，OOXML 的 `p:bg` 只接受一个 fill 表达不了 —— 于是过去只能让
 * main agent 在运行期照 `variants.json` 重放 3 个 op（`roleBackgrounds` 那条支路）。
 * 这里改成**构建期把每个角色的背景层栈留在它自己的母版页上**，下游建壳按角色复制即可，
 * 与预置走同一条消费路径，也不再需要任何运行期重放。
 *
 * 占位文本框：预置母版里有真实的 `[SECTION]`/`[SOURCE]`/`[PAGE]` 文本元素，
 * `pptx-writer` 的「字段由占位标记与几何定位当前 element ID」正是靠它们成立的。
 * 适配器过去只在 `template.json` 里声明 `chrome.fields` 的几何却不插元素，
 * 于是下游永远定位不到 —— 这里按 `fields` 逐个插入真占位文本框。
 */
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { copyFile, mkdir, mkdtemp, readdir, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const EMU_PER_PX = 9525;
const BBOX_TOL_PX = 2;
/** 本文件位于 `<skill>/scripts/adapt/`。 */
const HERE = dirname(fileURLToPath(import.meta.url));

export function policyOf(spec, page) {
  return (spec.page_appearance?.pages ?? []).find((p) => p.page === page)?.source_shape_policy?.elements ?? [];
}

/** 渲染器读不到上限时的保守退路：只影响批的大小，不影响产物正确性。 */
const SPIRE_BATCH_FALLBACK = 3;

/**
 * 找 ppt-template-generate 的 Spire 渲染器。
 *
 * 位置随布局变化：发布态在 `runtime/python/`，源码态在 `scripts/`。两个位置都试——
 * 写死单一路径会在另一种布局下静默判定「渲染器不存在」，缺的预览页永远补不上也不报错。
 */
export function resolveDefaultRendererScript() {
  const base = join(HERE, '..', '..', '..', 'ppt-template-generate');
  const candidates = [
    join(base, 'runtime', 'python', 'convert_to_images_spire.py'),
    join(base, 'scripts', 'convert_to_images_spire.py'),
  ];
  return candidates.find((candidate) => existsSync(candidate)) ?? candidates[0];
}

/**
 * 解析渲染器要用的 Python 解释器。
 *
 * 不硬编码 `python3`：Windows 上没有这个名字（是 `python` / `py`，或安装包自带的内嵌解释器），
 * 硬编码会让适配器的渲染整条失败。顺序为「显式环境变量 → 渲染器所属技能的技能内解释器 →
 * 平台默认名」，与 ppt-template-generate 自己的 `findPythonCmd` 同向。
 *
 * 技能内候选按 HERE 推导（与传入的 rendererScript 处于哪种布局无关），两种布局都覆盖。
 */
export function resolveSpirePython() {
  const explicit = process.env.PPT_TEMPLATE_PYTHON || process.env.PPT_MASTER_PYTHON;
  if (explicit) return explicit;
  const ptg = join(HERE, '..', '..', '..', 'ppt-template-generate');
  const bundled =
    process.platform === 'win32'
      ? [
          join(ptg, '.venv', 'Scripts', 'python.exe'),
          join(ptg, 'python', 'Scripts', 'python.exe'),
          join(ptg, 'tools', 'python', 'python.exe'),
        ]
      : [join(ptg, '.venv', 'bin', 'python'), join(ptg, 'python', 'bin', 'python3')];
  const hit = bundled.find((candidate) => existsSync(candidate));
  if (hit) return hit;
  return process.platform === 'win32' ? 'python' : 'python3';
}

/**
 * 解析渲染器 `--print-batch-limit` 的 JSON 输出；不可读时退到保守上限。
 * 纯函数，便于测试锁定「上限只有一个来源」这条契约。
 */
export function readBatchLimitProbe(stdout) {
  try {
    const value = JSON.parse(String(stdout ?? '').trim())?.max_slides;
    return Number.isInteger(value) && value >= 1 ? value : SPIRE_BATCH_FALLBACK;
  } catch {
    return SPIRE_BATCH_FALLBACK;
  }
}

const batchLimitCache = new Map();

/**
 * 单进程渲染页数上限的唯一来源是渲染器自己，适配器不得再自带一个常数。
 * 渲染器把上限收紧到 3 之后，适配器还写死着 10 页的 `--max-slides`，于是每次适配都以
 * 「必须在 1..3 之间」失败、chrome.png 生成不了，最终把 Agent 逼去手工补图。
 */
export function resolveSpireBatchLimit(rendererScript, pythonCmd = resolveSpirePython()) {
  if (!batchLimitCache.has(rendererScript)) {
    const probe = spawnSync(pythonCmd, [rendererScript, '--print-batch-limit'], { encoding: 'utf8' });
    batchLimitCache.set(rendererScript, probe.status === 0 ? readBatchLimitProbe(probe.stdout) : SPIRE_BATCH_FALLBACK);
  }
  return batchLimitCache.get(rendererScript);
}

/** 按上限把页码切成批；批内顺序即渲染顺序。 */
export function chunkPages(pages, limit) {
  const size = Number.isInteger(limit) && limit >= 1 ? limit : SPIRE_BATCH_FALLBACK;
  const out = [];
  for (let i = 0; i < pages.length; i += size) out.push(pages.slice(i, i + size));
  return out;
}

/**
 * 用模板包自带的 Spire 渲染器把 PPTX 指定页渲染成 PNG。
 *
 * Spire 免费版逐页渲染有硬上限，越限不报错而是静默产出许可提示图，所以这里
 * 按渲染器自己公布的上限切批（一批一个进程），并用 `--slides` / `--output-slides`
 * 让输出文件名保留原始页码——不再裁 deck，也不再依赖输出目录既有文件的排序。
 * 水印无法规避，随报告如实记录，不静默发货。
 */
export async function renderViaSpire({
  engine,
  bytes,
  keepPages,
  outDir,
  rendererScript,
  pythonCmd = resolveSpirePython(),
}) {
  const { openPptx } = engine;
  const work = await mkdtemp(join(tmpdir(), 'adapt-render-'));
  const deckPath = join(work, 'deck.pptx');
  await writeFile(deckPath, bytes);
  const requested = keepPages ?? Array.from({ length: (await openPptx(bytes)).deck.slides.length }, (_, i) => i + 1);
  const keep = [...new Set(requested)].filter((page) => Number.isInteger(page) && page >= 1).sort((a, b) => a - b);
  await mkdir(outDir, { recursive: true });
  if (!keep.length) return { files: [], pages: [], watermark: 'spire-presentation-free', batches: 0 };
  const batchLimit = resolveSpireBatchLimit(rendererScript, pythonCmd);
  const batches = chunkPages(keep, batchLimit);
  const fresh = await mkdtemp(join(tmpdir(), 'adapt-render-out-'));
  for (const batch of batches) {
    const r = spawnSync(
      pythonCmd,
      [
        rendererScript,
        `--input=${deckPath}`,
        `--output=${fresh}`,
        `--slides=${batch.join(',')}`,
        `--output-slides=${batch.join(',')}`,
      ],
      { encoding: 'utf8' },
    );
    if (r.status !== 0) {
      // spawn 本身失败（如 ENOENT）时 stderr/stdout 都为空，只有 r.error 说明原因
      const detail = r.error?.message || r.stderr || r.stdout || `spire 渲染失败（退出码 ${r.status}）`;
      throw new Error(String(detail).trim().slice(0, 300));
    }
  }
  const produced = new Map();
  for (const name of await readdir(fresh)) {
    const match = /^slide-(\d+)\.png$/.exec(name);
    if (match) produced.set(Number(match[1]), join(fresh, name));
  }
  const missing = keep.filter((page) => !produced.has(page));
  if (missing.length) throw new Error(`Spire 未生成请求页: ${missing.join(', ')}`);
  const files = [];
  for (const page of keep) {
    const target = join(outDir, `slide-${String(page).padStart(3, '0')}.png`);
    await copyFile(produced.get(page), target);
    files.push(target);
  }
  return { files, pages: keep, watermark: 'spire-presentation-free', batchLimit, batches: batches.length };
}

/**
 * 可作为固定家具保留的源元素类别。
 *
 * `paired_text_underline` 是标题下方那根短横。它被判为 `fixed: false` 是有道理的
 * （短横本该跟着文字走），但它在内容源页上位置稳定，正是页眉带唯一的装饰件；
 * 不保留它，铬层就只剩底色。
 */
const DECORATION_REASONS = ['paired_text_underline'];

/**
 * 未绑定的细装饰（条目旁那根短竖条）。
 *
 * 它长得像页眉家具，实际是**内容块自己的标记**：源稿里每个条目旁一根，几何随条目数与
 * 列宽变化。一旦按「稳定家具」处理（`DECORATION_REASONS` 里曾包含它），它就会被烘进
 * 角色母版，克隆该母版的每一页都复制一整排位置错位的条——真实事故：正文母版留下 10 根，
 * 18 个正文页全部带着，屏幕上就是正文页左侧/卡片边缘那些"小绿条"。
 * 因此默认一律不保留；只有显式 `--keep-accents` 才放行，并在报告里告警。
 */
const UNBOUND_ACCENT_REASON = 'unbound_thin_accent';

/**
 * 「稳定的才是家具」要按容差聚类 + 多数票判定，不能用精确 key 求交集。
 *
 * 旧实现把 bbox 四舍五入成整数当 key、再取所有内容源页的交集：
 * 本包四张内容源页的标题短横分别在 y=16.1 / 14.8 / 14.5 / 14.3，
 * 精确 key 互不相等 → 交集为空 → 连标题短横也被判成「不稳定」丢掉，
 * 铬层 `kept=0`，每页顶部只剩底色。
 * 容差取「同一种家具在源页之间的取整误差」，用轴容差做单链聚类。
 * 网格量化会在容差边界上把同一件家具劈成两簇（实测 y=16.1 与 14.8 就落在不同格），
 * 因此这里不用量化 key。
 */
const STABILITY_TOLERANCE_PCT = { x: 1.0, y: 2.0, w: 1.2, h: 0.4 };

function sameFurniture(cluster, box) {
  const tolerance = STABILITY_TOLERANCE_PCT;
  return (
    Math.abs(cluster.x - Number(box.x)) <= tolerance.x &&
    Math.abs(cluster.y - Number(box.y)) <= tolerance.y &&
    Math.abs(cluster.w - Number(box.w)) <= tolerance.w &&
    Math.abs(cluster.h - Number(box.h)) <= tolerance.h
  );
}

/** 统计内容源页上跨页复现的装饰件：命中 ≥ 半数（至少 2 张）源页即为固定家具。 */
export function stableDecorationKeys(spec, role) {
  const variant = spec.page_appearance.variants.find((v) => v.page_role === role);
  const pages = variant?.source_pages ?? [];
  const clusters = [];
  for (const page of pages) {
    for (const element of policyOf(spec, page)) {
      if (!DECORATION_REASONS.includes(element.reason)) continue;
      const box = element.bbox_pct ?? {};
      let cluster = clusters.find((item) => item.reason === element.reason && sameFurniture(item, box));
      if (!cluster) {
        cluster = {
          reason: element.reason,
          x: Number(box.x),
          y: Number(box.y),
          w: Number(box.w),
          h: Number(box.h),
          pages: new Set(),
          members: [],
        };
        clusters.push(cluster);
      }
      cluster.members.push({ page, element });
      cluster.pages.add(page);
    }
  }
  // 交叉验证的最小样本是 2：只有两张源页时 ceil(2/2)=1，等于「不做跨页比对」，
  // 任何只出现在一张源页上的装饰都会被判成稳定家具（真实事故：正文母版因此留下 10 根
  // 条目标记，被 18 个正文页克隆）。所以 ≥2 张源页时阈值至少为 2；单页源页无从比较，仍取 1。
  const majority = pages.length >= 2 ? Math.max(2, Math.ceil(pages.length / 2)) : 1;
  const stable = clusters.filter((cluster) => cluster.pages.size >= majority);
  return { pages, clusters, stable, majority };
}

/**
 * 选铬层母版页：取稳定家具命中最多的内容源页。
 *
 * 旧实现固定取 `source_pages[0]`。本包 content 的源页是 [8,11,16,17]，
 * 而页 8 恰好是四张里唯一没有任何 fixed 元素的一张 —— 拿它当母版必然 kept=0。
 */
export function pickChromeMasterPage(spec, role, plan) {
  const variant = spec.page_appearance.variants.find((v) => v.page_role === role);
  const pages = variant?.source_pages ?? [];
  const stable = plan?.stable ?? [];
  let best = null;
  for (const page of pages) {
    const hits = stable.filter((cluster) => cluster.pages.has(page)).length;
    if (!best || hits > best.hits) best = { page, hits };
  }
  return best?.page ?? (spec.page_appearance?.pages ?? []).find((p) => p.resolved_role === role)?.page;
}

/**
 * 母版页上要保留的元素：全画布背景 + 稳定装饰件。
 *
 * 未绑定细装饰（`unbound_thin_accent`）不在稳定家具的候选里：即使它在每张源页上都出现，
 * 它也是条目旁的标记条，位置跟着内容块走。显式 `--keep-accents` 时才会被放行，并由调用方
 * 写 warning（见 `buildChromeDeck`）。
 */
export function wantedFurniture(spec, pageNo, plan, keepAccents) {
  const stable = plan?.stable ?? [];
  const background = policyOf(spec, pageNo).filter((e) => e.reason === 'full_canvas_background');
  const decorations = [];
  const kept = new Set();
  for (const element of policyOf(spec, pageNo)) {
    if (element.reason === UNBOUND_ACCENT_REASON) {
      if (keepAccents) decorations.push(element);
      continue;
    }
    if (!DECORATION_REASONS.includes(element.reason)) continue;
    const cluster = stable.find(
      (item) => item.reason === element.reason && item.pages.has(pageNo) && sameFurniture(item, element.bbox_pct ?? {}),
    );
    if (!cluster || kept.has(cluster)) continue;
    kept.add(cluster);
    decorations.push(element);
  }
  return { background, decorations };
}

/**
 * 归一化 `bbox_pct`。
 *
 * 同一份模板包里这个字段有两种形状：`source_shape_policy.elements` 用 `{x,y,w,h}`，
 * `page_appearance.pages[].layers` 用 `{left_pct,top_pct,width_pct,height_pct}`。
 * 不归一化就把层栈喂给 `matchKeepers`，宽高会读成 NaN、任何元素都匹配不上 ——
 * 层栈里的遮罩层因此永远烘不进母版页。
 */
export function normalizeBboxPct(box = {}) {
  return {
    x: Number(box.left_pct ?? box.x),
    y: Number(box.top_pct ?? box.y),
    w: Number(box.width_pct ?? box.w),
    h: Number(box.height_pct ?? box.h),
  };
}

/**
 * 把策略里的 bbox 百分比换算成画布像素。
 *
 * 匹配必须在**同一单位域**里做：这里产出像素，`el.transform.offset` 也是 EMU→像素。
 * 早先把 `bbox_pct.w / 100`（比例，如 0.07）直接和 `o.cx / EMU_PER_PX`（像素，如 90）
 * 比较，任何非零宽高的元素都不可能落进 ±2px 容差，`kept` 恒为 0 —— 标题短横因此
 * 永远进不了铬层，只能靠绘制端手画（实测一个 run 画了 0/13 页，另一个 12/13）。
 */
function bboxPctToPx(box, canvas) {
  const norm = normalizeBboxPct(box);
  return [
    (norm.x / 100) * canvas.width,
    (norm.y / 100) * canvas.height,
    (norm.w / 100) * canvas.width,
    (norm.h / 100) * canvas.height,
  ];
}

function matchKeepers(elements, wanted, canvas = { width: 1280, height: 720 }) {
  const used = new Set();
  const keep = [];
  const unmatched = [];
  for (const w of wanted) {
    const target = bboxPctToPx(w.bbox_pct, canvas);
    const wantsPicture = Boolean(w.image_path || w.media_path || w.image_target || w.image_rel_id);
    const cands = elements
      .map((el, i) => ({ el, i, o: el.transform.offset }))
      .filter(
        ({ i, o }) =>
          !used.has(i) &&
          Math.abs(o.x / EMU_PER_PX - target[0]) <= BBOX_TOL_PX &&
          Math.abs(o.y / EMU_PER_PX - target[1]) <= BBOX_TOL_PX &&
          Math.abs(o.cx / EMU_PER_PX - target[2]) <= BBOX_TOL_PX &&
          Math.abs(o.cy / EMU_PER_PX - target[3]) <= BBOX_TOL_PX,
      )
      .sort((a, b) => (wantsPicture ? (b.el.type === 'picture') - (a.el.type === 'picture') : 0));
    if (!cands.length) {
      unmatched.push(w);
      continue;
    }
    used.add(cands[0].i);
    keep.push({ el: cands[0].el, wanted: w });
  }
  return { keep, unmatched };
}

/**
 * 角色母版页的固定顺序。
 *
 * `content` 必须排在 0：`chrome.slideIndex` 一直是「正文母版在模板里的下标」，
 * `preview/chrome.png` 也一直渲染第 1 页；把正文页固定在 0，这两条既有约定都不用改。
 */
export const ROLE_PAGE_ORDER = ['content', 'cover', 'section', 'closing', 'toc'];

/**
 * 需要页码槽的「正文型」角色。
 *
 * 建壳按 `page-plan.json` 的逐页 `role` 克隆角色母版，所以目录页 / 章节过渡页也会直接
 * 复制自己的母版；只在 `content` 页发 `[PAGE]` 的话，这两类页克隆后就既没页码也没栏目，
 * 表现正是「目录/章节页没有母版感」。栏目标 `[SECTION]` 仍只发给正文页：目录页和章节页
 * 有自己的大标题 / 大编号，再压一行栏目会抢位置。
 */
const BODY_CHROME_ROLES = new Set(['content', 'toc', 'section']);

/** 模板包里实际带外观层栈的角色，按 `ROLE_PAGE_ORDER` 归位；未列出的角色排在后面。 */
export function chromeRoles(spec) {
  const seen = [];
  for (const variant of spec.page_appearance?.variants ?? []) {
    const role = variant?.page_role;
    if (role && !seen.includes(role)) seen.push(role);
  }
  const ordered = ROLE_PAGE_ORDER.filter((role) => seen.includes(role));
  return [...ordered, ...seen.filter((role) => !ROLE_PAGE_ORDER.includes(role))];
}

/** 元素的画布像素盒 `[x, y, cx, cy]`。 */
function elementPx(el) {
  const o = el.transform.offset;
  return [o.x / EMU_PER_PX, o.y / EMU_PER_PX, o.cx / EMU_PER_PX, o.cy / EMU_PER_PX];
}

function isFullCanvas(el, canvas) {
  const [x, y, cx, cy] = elementPx(el);
  return (
    Math.abs(x) <= BBOX_TOL_PX &&
    Math.abs(y) <= BBOX_TOL_PX &&
    Math.abs(cx - canvas.width) <= BBOX_TOL_PX &&
    Math.abs(cy - canvas.height) <= BBOX_TOL_PX
  );
}

function hasVisibleText(el) {
  return Boolean(el.text?.paragraphs?.some((p) => p.runs?.some((r) => String(r.text ?? '').trim())));
}

function isGradientShape(el) {
  return el.type !== 'picture' && el.fill?.type === 'gradient';
}

/**
 * 背景层栈兜底保留。
 *
 * 源稿把「实景图打底 + 渐变遮罩」表达成两张全画布元素（`<p:pic>` 与带 `<a:gradFill>`
 * 的 `<p:sp>`，实测都是 (0,0,1280,720)）。`source_shape_policy` 只把其中一部分标成
 * `full_canvas_background`，只按 reason 取会让书挡母版页丢掉图片或遮罩、退化成纯色底。
 * 所以按「几何 + 类型」再兜一层；一律排除带可见文字的元素（文字属于内容，不属于铬层）。
 */
function backgroundLayerKeepers(slide, canvas) {
  return slide.elements.filter(
    (el) => !hasVisibleText(el) && isFullCanvas(el, canvas) && (el.type === 'picture' || isGradientShape(el)),
  );
}

/** `#RRGGBBAA` 里的 alpha 通道（0..1）；6 位色视为不透明。 */
function alphaChannel(color) {
  const match = /^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})$/.exec(String(color ?? ''));
  return match ? Number.parseInt(match[1], 16) / 255 : 1;
}

/**
 * 遮罩形状的不透明度：渐变取停上的最大值，实色只认半透。
 *
 * 不透明实色是色块或底色，不是遮罩——把它算成遮罩会让「有效可见度」凭空归零。
 */
function maskAlphaOf(el) {
  const fill = el.fill;
  if (!fill) return 0;
  if (fill.type === 'gradient') {
    let max = 0;
    for (const stop of fill.stops ?? []) max = Math.max(max, alphaChannel(stop.color));
    return max;
  }
  if (fill.type === 'solid') {
    const alpha = alphaChannel(fill.color);
    return alpha < 1 ? alpha : 0;
  }
  return 0;
}

/**
 * 允许把遮罩层烘进母版的角色。
 *
 * 正文母版会被每个正文页克隆：内容页里的半透卡片/色带一旦按这条规则烘进去，成品就是每页
 * 多一块，与「条目标记被当家具」（`DECORATION_REASONS` 的注释）同一种事故。所以只放行书挡角色。
 */
const MASK_ROLES = new Set(['cover', 'section', 'closing']);

/**
 * 层栈里必须保住的遮罩/叠加层。
 *
 * 源稿的书挡页遮罩常是**实色半透矩形**（`<a:solidFill>` + `<a:alpha>`），不是渐变：
 * 封面 93.7% 白遮罩、章节页 80% 白遮罩都是这个形态。只按 `source_shape_policy.reason`
 * （`full_canvas_background`）取、再按「picture / gradient」兜底，两者都覆盖不到 solid，
 * 遮罩就整层被删、母版页只剩 `<p:bg>` 实景图；成品克隆该母版页后标题直接压在满强度插画上，
 * 文字不可读（2026-10-29 两跑真实事故）。
 *
 * `page_appearance.pages[].layers` 本来就带着几何与 `fill_opacity_pct`，这里翻成与其他
 * keeper 同形的条目，交给 `matchKeepers` 按 bbox 定位；命中的元素**原样保留**即保留
 * `<a:alpha>`，不重写 XML。
 */
export function maskLayerKeepers(spec, pageNo, role) {
  if (!MASK_ROLES.has(role)) return [];
  const page = (spec.page_appearance?.pages ?? []).find((p) => p.page === pageNo);
  return (
    (page?.layers ?? [])
      .filter((layer) => layer && layer.kind !== 'image' && layer.fidelity_required === true && layer.bbox_pct)
      // 不透明且铺满画布的实色层等价于页面底色（通常来自 `<p:bg>`），烘进母版没有意义。
      .filter((layer) => !(Number(layer.fill_opacity_pct ?? 100) >= 100 && isFullBox(layer.bbox_pct)))
      .map((layer) => ({
        reason: layer.kind === 'gradient' ? 'mask_layer_gradient' : 'mask_layer_solid',
        bbox_pct: normalizeBboxPct(layer.bbox_pct),
        fill_opacity_pct: layer.fill_opacity_pct,
        source_element_id: layer.source_element_id,
      }))
  );
}

function isFullBox(bbox) {
  const norm = normalizeBboxPct(bbox);
  return norm.x <= 0.5 && norm.y <= 0.5 && norm.w >= 99.5 && norm.h >= 99.5;
}

/**
 * 角色母版页的**全部候选源页**，按「稳定家具命中数、是否模板包声明、页序」排序。
 *
 * 旧实现只看 `variants[].source_pages`（模板包为每个角色只收敛出一页），于是适配器没有
 * 任何选择余地 —— 章节母版永远取自列在最前的那一页。`page_appearance.pages` 里其实记着
 * 该角色的所有源页（本案例 5 个 section 页），这里把它们一并取出来。
 *
 * 「是否声明」是第二顺位：稳定家具全为 0 命中时（细装饰不再算家具后的常态），只按页序排
 * 会让母版落到模板包没抽样过的页上，铬层因此与九格证据脱节。
 */
export function candidateSourcePages(spec, role, plan) {
  const variant = spec.page_appearance?.variants?.find((v) => v.page_role === role);
  const declared = variant?.source_pages ?? [];
  const known = (spec.page_appearance?.pages ?? [])
    .filter((page) => page.resolved_role === role)
    .map((page) => page.page);
  const stable = plan?.stable ?? [];
  const declaredSet = new Set(declared);
  return [...new Set([...declared, ...known])]
    .map((page) => ({
      page,
      hits: stable.filter((cluster) => cluster.pages.has(page)).length,
      declared: declaredSet.has(page) ? 0 : 1,
    }))
    .sort((a, b) => b.hits - a.hits || a.declared - b.declared || a.page - b.page)
    .map((entry) => entry.page);
}

/**
 * 背景实景图的**结构性**可辨识度：裁剪存活比 × 图片透明度 × (1 − 遮罩最大不透明度)。
 *
 * 量的是"这张图最终还能剩下多少"：本案例 0.3 × (1 − 0.95) = 1.5% 起、最好处 9%，
 * 所以配图偏暗的角色页在视觉上就是纯色页。判据只做能确定的事：没有全画布图、裁剪为空、
 * 透明度为 0 三种情况可以直接否掉；"到底好不好看"要渲染才知道，不在结构判据里假装。
 *
 * 图片既可能在 `<p:pic>` 元素里，也可能在 `<p:bg>` 的 blipFill 里（两跑都是后者）。
 * 只认元素会把「有图」判成「没图」（`no-full-canvas-picture`），书挡页验收于是永远错在
 * 同一个理由上、而真正被删掉的遮罩层反而没人看。遮罩同理：实色半透与渐变都要算。
 */
export function pictureVisibility(slide, canvas) {
  const elements = slide?.elements ?? [];
  const full = elements.filter((el) => isFullCanvas(el, canvas));
  const background = slide?.background;
  const pictures = [
    ...full.filter((el) => el.type === 'picture'),
    ...(background?.type === 'image'
      ? [{ srcRect: background.fillRect, opacity: typeof background.alpha === 'number' ? background.alpha : 1 }]
      : []),
  ];
  if (!pictures.length) return { visible: false, reason: 'no-full-canvas-picture', effectivePct: 0 };
  let maskMaxAlpha = 0;
  for (const shape of elements) {
    if (hasVisibleText(shape)) continue;
    maskMaxAlpha = Math.max(maskMaxAlpha, maskAlphaOf(shape));
  }
  let best = { visible: false, reason: 'crop-empty', effectivePct: 0 };
  for (const picture of pictures) {
    const rect = picture.srcRect ?? {};
    const alive = Math.max(0, 1 - ((rect.l ?? 0) + (rect.r ?? 0))) * Math.max(0, 1 - ((rect.t ?? 0) + (rect.b ?? 0)));
    const opacity = typeof picture.opacity === 'number' ? picture.opacity : 1;
    const effective = alive * opacity * Math.max(0, 1 - maskMaxAlpha);
    const candidate = {
      visible: alive > 0 && opacity > 0,
      reason: alive > 0 ? (opacity > 0 ? 'ok' : 'picture-transparent') : 'crop-empty',
      cropAlivePct: Math.round(alive * 100),
      opacity,
      maskMaxAlphaPct: Math.round(maskMaxAlpha * 100),
      effectivePct: Math.round(effective * 1000) / 10,
    };
    if (candidate.effectivePct > best.effectivePct) best = candidate;
  }
  return best;
}

/**
 * 母版/版式里是否已经有 `slidenum` 活页码。
 *
 * 存在理由：真实会话里模板同时带**两套页码**——源稿母版的 `<a:fld type="slidenum">` 由
 * PowerPoint 自动算号，我们又在正文母版上插了一个 `[PAGE]` 文本框。于是同一页右下角出现
 * 两个号（一个灰、一个蓝），且 `[PAGE]` 一旦没被回填就原样印在页面上（目录页正是如此）。
 * 页码只能有一个来源：母版已有时，不再插占位框。
 */
export function chainHasSlideNumber(archive, slide) {
  for (const part of [slide?.layoutPath, slide?.masterPath]) {
    if (part && /type="slidenum"/.test(archive?.readText?.(part) ?? '')) return true;
  }
  return false;
}

/**
 * 纯函数：从一段 XML 里删掉承载 `slidenum` 活页码的 `<p:sp>`。
 *
 * 只做字符串级切除，不解析 XML —— 母版/版式里的这个形状就是「一个文本框 + 一个字段」，
 * 切除后 PowerPoint 不再自动画页码，页码改由 `[PAGE]` 槽提供（与 17 套预置同构）。
 * 返回删掉的个数，0 表示这段 XML 里没有该字段。
 */
export function stripSlideNumberFields(xml) {
  let removed = 0;
  const out = String(xml).replace(/<p:sp\b[\s\S]*?<\/p:sp>/g, (block) => {
    if (!block.includes('type="slidenum"')) return block;
    removed += 1;
    return '';
  });
  return { xml: out, removed };
}

/**
 * 就地剥掉母版/版式里的 `slidenum`。
 *
 * 必须改 `archive.entries`（引擎的 buildZip 按 entries 逐条写出，改 `archive.zip` 不会落盘）。
 */
export function stripSlideNumbersFromArchive(archive) {
  let removed = 0;
  for (const path of [...archive.entries.keys()]) {
    if (!/^ppt\/(slideMasters|slideLayouts)\/[^/]+\.xml$/.test(path)) continue;
    const text = new TextDecoder().decode(archive.entries.get(path));
    if (!text.includes('type="slidenum"')) continue;
    const result = stripSlideNumberFields(text);
    if (!result.removed) continue;
    archive.entries.set(path, new TextEncoder().encode(result.xml));
    removed += result.removed;
  }
  return removed;
}

/** 按 `chrome.fields` 插入真占位文本框；返回每个字段的落位记录。 */
function insertPlaceholders(addElement, slide, fields, style, report) {
  const created = [];
  for (const [key, field] of Object.entries(fields ?? {})) {
    if (!field?.placeholder || !field?.box) continue;
    const { x, y, cx, cy } = field.box;
    const el = addElement(slide, {
      kind: 'textbox',
      offset: {
        x: Math.round(x * EMU_PER_PX),
        y: Math.round(y * EMU_PER_PX),
        cx: Math.round(cx * EMU_PER_PX),
        cy: Math.round(cy * EMU_PER_PX),
      },
      paragraphs: [
        {
          runs: [
            {
              text: field.placeholder,
              ...(style?.fontSizePt ? { fontSize: style.fontSizePt } : {}),
              ...(style?.color ? { color: style.color } : {}),
              ...(style?.fontFamily ? { fontFamily: style.fontFamily } : {}),
              ...(style?.eaFont ? { eaFont: style.eaFont } : {}),
            },
          ],
          align: 'left',
        },
      ],
    });
    created.push({ key, placeholder: field.placeholder, elementId: el?.id ?? null });
  }
  if (!created.length) report.notes.push('内容页未声明 chrome.fields，未插入占位文本框');
  return created;
}

/**
 * 产出**多页母版**：每个页面角色一页，各页保留自己的背景层栈与稳定家具，
 * 删掉其余元素与其余页；正文型角色（正文/目录/章节）额外插入 `chrome.fields` 的占位文本框
 * （正文页给全部字段，目录/章节页只给页码槽）。
 *
 * 返回 `{ rolePages, pageCount, pages, problems }`，`rolePages` 是 角色 → 母版页下标，
 * 写进 `template.json` 的 `chrome.rolePages`，下游建壳据此按角色复制。
 */
export async function buildChromeDeck({
  engine,
  sourceBytes,
  spec,
  outPath,
  keepAccents,
  fields = {},
  placeholderStyle,
  report,
}) {
  const { openPptx, deleteElement, deleteSlide, savePptxToFile, moveSlide, addElement, getSections, setSections } =
    engine;
  const opened = await openPptx(sourceBytes);
  const canvas = { width: spec.slide_size.width_px, height: spec.slide_size.height_px };
  const roles = chromeRoles(spec);
  if (!roles.length) throw new Error('模板包里没有 page_appearance.variants，无法确定角色母版页');

  const problems = [];
  const pages = [];
  const bookendVerification = {};
  for (const role of roles) {
    const plan = stableDecorationKeys(spec, role);
    // 多候选 + 结构性可辨识度：在所有同角色源页里挑"背景图确实画得出来"的那一页。
    let pageNo = null;
    let visibility = null;
    let bestScore = Number.NEGATIVE_INFINITY;
    for (const candidate of candidateSourcePages(spec, role, plan)) {
      const candidateSlide = opened.deck.slides[candidate - 1];
      if (!candidateSlide) continue;
      const check = pictureVisibility(candidateSlide, canvas);
      const score = (check.visible ? 1000 : 0) + check.effectivePct;
      if (score > bestScore) {
        bestScore = score;
        pageNo = candidate;
        visibility = check;
      }
    }
    if (!pageNo) pageNo = pickChromeMasterPage(spec, role, plan);
    if (!pageNo) {
      report.warnings.push(`角色 ${role} 没有可用源页，跳过其母版页`);
      continue;
    }
    if (pages.some((p) => p.sourcePage === pageNo)) {
      report.warnings.push(`角色 ${role} 与已取母版页重合（页 ${pageNo}），跳过`);
      continue;
    }
    const slide = opened.deck.slides[pageNo - 1];
    if (!slide) {
      report.warnings.push(`角色 ${role} 的源页 ${pageNo} 越界，跳过`);
      continue;
    }

    const { background, decorations } = wantedFurniture(spec, pageNo, plan, keepAccents);
    const accents = policyOf(spec, pageNo).filter((e) => e.reason === UNBOUND_ACCENT_REASON);
    // wantedFurniture 在 keepAccents 时已把细装饰并入 decorations；这里不能只取 accents，
    // 否则稳定的 paired_text_underline 会被一起丢掉。
    const keptDecorations = decorations;
    const keptAccents = keptDecorations.filter((e) => e.reason === UNBOUND_ACCENT_REASON).length;
    if (keptAccents) {
      // 这些条会被克隆该母版的每一页复制。默认路径已经把它们挡在门外，走到这里说明显式开了
      // --keep-accents——必须让人在报告里看见，而不是事后在成品页上发现一排错位的绿条。
      report.warnings.push(
        `[${role}] --keep-accents 把 ${keptAccents} 根未绑定细装饰（${UNBOUND_ACCENT_REASON}）烘进了角色母版：` +
          '克隆该母版的每一页都会复制它们。确认它们是跨页家具而不是条目标记，否则去掉该参数重新适配。',
      );
    }

    let { keep, unmatched } = matchKeepers(slide.elements, [...background, ...keptDecorations], canvas);
    let mode = 'role-chrome';
    if (unmatched.length) {
      // 校验闸门第一级：退到只保留全画布背景
      report.warnings.push(`[${role}] 铬层元素匹配有 ${unmatched.length} 个未命中，退到「仅背景层」`);
      ({ keep, unmatched } = matchKeepers(slide.elements, background, canvas));
      mode = 'background-only-fallback';
    }
    if (unmatched.length) {
      report.warnings.push(`[${role}] 背景层仍无法可靠匹配，退到空白铬层（仅继承 layout 底色）`);
      keep = [];
      mode = 'blank-fallback';
    }

    const keepIds = new Set(keep.map((k) => k.el.id));
    const bonus = backgroundLayerKeepers(slide, canvas).filter((el) => !keepIds.has(el.id));
    for (const el of bonus) keepIds.add(el.id);

    // 层栈驱动的遮罩层。它**不参与**上面的 unmatched 闸门：层栈里可能有合成 id
    // （`profile-full-bleed-*`）在源页里没有同 id 元素，那是包侧事实，不该让整页降级成空白铬层。
    const maskWant = maskLayerKeepers(spec, pageNo, role);
    const maskHit = matchKeepers(slide.elements, maskWant, canvas);
    if (maskWant.length && maskHit.keep.length < maskWant.length) {
      report.warnings.push(
        `[${role}] 层栈声明 ${maskWant.length} 个遮罩/叠加层，源页只定位到 ${maskHit.keep.length} 个：` +
          '其余层取不回来，成品该角色会少一层',
      );
    }
    for (const hit of maskHit.keep) {
      keep.push(hit);
      keepIds.add(hit.el.id);
    }

    for (const el of [...slide.elements]) {
      if (!keepIds.has(el.id) && !deleteElement(opened, slide, el.id)) {
        report.warnings.push(`[${role}] 删除元素失败：${el.id}`);
      }
    }

    const backgroundLayers = [...keep.map((k) => k.el), ...bonus].filter(
      (el) => el.type === 'picture' || isGradientShape(el),
    ).length;
    const entry = {
      role,
      sourcePage: pageNo,
      mode,
      kept: keepIds.size,
      keptReasons: [...new Set(keep.map((k) => k.wanted.reason))],
      droppedAccents: accents.length - keptDecorations.filter((e) => e.reason === UNBOUND_ACCENT_REASON).length,
      stableDecorations: plan.stable.length,
      backgroundLayers,
      backgroundVisibility: visibility,
      masks: maskHit.keep.map((hit) => ({
        reason: hit.wanted.reason,
        bbox_pct: hit.wanted.bbox_pct,
        fill_opacity_pct: hit.wanted.fill_opacity_pct,
        source_element_id: hit.wanted.source_element_id,
        elementId: hit.el.id,
      })),
      placeholders: [],
    };
    if (role !== 'content') {
      // 只在"该角色本来就有实景图"时才对可辨识度负责：纯色角色的书挡页没有图是设计，不是缺陷。
      const declared = (spec.page_appearance?.pages ?? []).find((page) => page.page === pageNo);
      const expectsImage = (declared?.layers ?? []).some((layer) => layer?.kind === 'image');
      const ok = !expectsImage || Boolean(visibility?.visible);
      bookendVerification[role] = {
        page: pageNo,
        expectsImage,
        verified: ok,
        reason: expectsImage ? (visibility?.reason ?? 'unknown') : 'solid-by-design',
        effectivePct: expectsImage ? (visibility?.effectivePct ?? 0) : 0,
        maskLayers: entry.masks.length,
        fallback: ok ? null : 'flat-background',
      };
    }
    if (BODY_CHROME_ROLES.has(role)) {
      // 页码单一来源，且**优先保住 chrome.fields.page 这个槽**（17 套预置都是这个形态）。
      // 做法：先剥掉源稿母版/版式的 slidenum 活页码；剥不掉（无该字段或形状结构异常）才退到
      // 「不发槽、页码交给母版」，避免同一页出现两个号、或 [PAGE] 没被回填就印在页面上。
      const hasSlideNumber = chainHasSlideNumber(opened.archive, slide);
      if (hasSlideNumber) {
        const removed = stripSlideNumbersFromArchive(opened.archive);
        if (removed > 0) {
          entry.pageNumberSource = 'chrome-placeholder';
          report.notes.push(
            `已移除源稿母版/版式中的 ${removed} 个 slidenum 字段，页码改由 chrome.fields.page 槽提供（与预置包同构）`,
          );
        } else if (fields?.page) {
          delete fields.page; // 与稍后写进 template.json 的 chrome.fields 保持同一份事实
          entry.pageNumberSource = 'master-slidenum';
          report.notes.push('源稿 slidenum 无法移除，页码改由母版提供；不发射 chrome.fields.page（避免双页码）');
        }
      }
      // 目录页 / 章节页只拿页码槽：它们自己的大标题、大编号就是版面主角，再压一行 [SECTION]
      // 会抢位置；正文页才需要栏目行。
      const roleFields = role === 'content' ? fields : fields?.page ? { page: fields.page } : {};
      entry.placeholders = insertPlaceholders(addElement, slide, roleFields, placeholderStyle, report);
      if (!entry.pageNumberSource) entry.pageNumberSource = 'chrome-placeholder';
    } else {
      entry.pageNumberSource = 'none';
    }
    pages.push(entry);
  }
  if (!pages.length) throw new Error('模板包里没有任何可用的角色母版页');

  // 书挡角色缺页不能静默：少一个母版页 = 该角色只能由 main agent 全手绘（目录/收尾页的
  // 「没有母版感」正是这么来的）。只告警、不阻断，避免旧包直接跑不动。
  for (const role of ['cover', 'toc', 'closing']) {
    if (!pages.some((page) => page.role === role)) {
      report.warnings.push(`书挡角色 ${role} 没有母版页（源包未发该角色的外观变体）：该角色只能由 main agent 全手绘`);
    }
  }

  // 删掉没被任何角色用作母版页的源页（从后往前删，下标才不会移位）。
  const keepPageNos = new Set(pages.map((p) => p.sourcePage));
  for (let i = opened.deck.slides.length - 1; i >= 0; i -= 1) {
    if (!keepPageNos.has(i + 1)) deleteSlide(opened, i);
  }

  // 剩余页保持源稿相对顺序，因此下标 = 小于本页源页号的已保留页数。
  const rankOf = (sourcePage) => pages.filter((p) => p.sourcePage < sourcePage).length;
  const contentEntry = pages.find((p) => p.role === 'content');
  const contentRank = contentEntry ? rankOf(contentEntry.sourcePage) : 0;
  if (contentRank > 0) moveSlide(opened, contentRank, 0);
  const rolePages = {};
  for (const entry of pages) {
    const rank = rankOf(entry.sourcePage);
    rolePages[entry.role] = rank === contentRank ? 0 : rank < contentRank ? rank + 1 : rank;
  }

  // 派生模板不继承源稿的 PowerPoint 节：源稿用节组织「业务框架 / 数据看板 / 漏斗模型…」这类
  // 样例库分类，对只剩几个角色母版的新模板没有意义，还会在 PowerPoint/WPS 左侧栏露出。
  const inheritedSections = getSections(opened);
  if (inheritedSections.length) {
    setSections(opened, []);
    report.notes.push(`已清除源稿继承的 ${inheritedSections.length} 个节`);
  }

  await mkdir(dirname(outPath), { recursive: true });
  await savePptxToFile(opened, outPath);

  // 校验闸门第二级：重新打开产物核对页数、每页背景层与占位文本框。
  const back = await openPptx(await readFile(outPath));
  if (back.deck.slides.length !== pages.length) {
    problems.push(`产物页数 ${back.deck.slides.length} ≠ 期望 ${pages.length}`);
  }
  for (const entry of pages) {
    const slide = back.deck.slides[rolePages[entry.role]];
    if (!slide) {
      problems.push(`角色 ${entry.role} 的母版页下标 ${rolePages[entry.role]} 越界`);
      continue;
    }
    const layers = slide.elements.filter(
      (el) => !hasVisibleText(el) && isFullCanvas(el, canvas) && (el.type === 'picture' || isGradientShape(el)),
    ).length;
    if (entry.backgroundLayers > 0 && layers < entry.backgroundLayers) {
      problems.push(`角色 ${entry.role} 背景层 ${layers} < 期望 ${entry.backgroundLayers}`);
    }
    for (const field of entry.placeholders) {
      const hit = slide.elements.some((el) =>
        el.text?.paragraphs?.some((p) => p.runs?.some((r) => String(r.text ?? '').trim() === field.placeholder)),
      );
      if (!hit) problems.push(`角色 ${entry.role} 占位标记未落页：${field.placeholder}`);
    }
    // 遮罩层复核：明明决定保留、也被 `deleteElement` 放过了，仍可能在存盘/重开后不见。
    // 这一层不靠「层数够不够」判（全画布才算的层数看不见半幅宽遮罩），按 bbox 逐个核对。
    for (const mask of entry.masks ?? []) {
      const target = bboxPctToPx(mask.bbox_pct, canvas);
      const hit = slide.elements.some((el) => {
        const [x, y, cx, cy] = elementPx(el);
        return (
          Math.abs(x - target[0]) <= BBOX_TOL_PX &&
          Math.abs(y - target[1]) <= BBOX_TOL_PX &&
          Math.abs(cx - target[2]) <= BBOX_TOL_PX &&
          Math.abs(cy - target[3]) <= BBOX_TOL_PX
        );
      });
      if (!hit) {
        problems.push(
          `角色 ${entry.role} 的遮罩层未落页（${mask.reason}，不透明度 ${mask.fill_opacity_pct ?? 100}%，` +
            `${Math.round(target[2])}×${Math.round(target[3])}px）`,
        );
      }
    }
    // 页码单一来源的产物侧复核：槽在时，母版就必须真的不再带 slidenum。
    if (entry.pageNumberSource === 'chrome-placeholder' && chainHasSlideNumber(back.archive, slide)) {
      problems.push(`角色 ${entry.role} 同时存在 [PAGE] 槽与母版 slidenum（会出现双页码）`);
    }
  }

  // 复核问题不能只躺在 chromeDeck.problems 里：进 warnings 才会让 ok=false 并被披露，
  // 调用方（adapt-template-pack）据 problems 非空以非零码退出。
  for (const problem of problems) report.warnings.push(`铬层产物复核失败：${problem}`);

  const contentPage = pages.find((p) => p.role === 'content') ?? pages[0];
  // 「视觉上接近纯色」是源稿事实（实景图被 80–95% 遮罩压住），不是缺陷；但必须让人看见，
  // 否则事后会把「遮罩压得狠」误读成「遮罩丢了」。判据用有效可见度，不用 verified ——
  // verified 表示「期望的层都在」，两件事不能混。
  const flatBookends = Object.entries(bookendVerification)
    .filter(([, entry]) => entry.expectsImage && entry.effectivePct < 10)
    .map(([role]) => role);
  if (flatBookends.length) {
    report.warnings.push(
      `书挡页背景接近纯色：${flatBookends.join('、')}（实景图有效可见度 < 10%，层栈已按模板包保留；视觉对比由文字与色块承担）`,
    );
  }
  report.chromeDeck = {
    mode: 'role-pages',
    pageCount: pages.length,
    rolePages,
    pages,
    bookendVerification,
    verified: problems.length === 0,
    problems,
  };
  // 兼容既有报告读者（template-pack.md 提到 chromePptx.mode）：指向正文母版页。
  report.chromePptx = {
    mode: contentPage.mode,
    sourcePage: contentPage.sourcePage,
    kept: contentPage.kept,
    keptReasons: contentPage.keptReasons,
    droppedAccents: contentPage.droppedAccents,
    stableDecorations: contentPage.stableDecorations,
    verified: problems.length === 0,
    problems,
  };
  // 页码归属要落进 template.json（不能只留在报告里）：下游据此决定「要不要清空 [PAGE] 槽」。
  const pageNumberSource = contentPage.pageNumberSource ?? 'chrome-placeholder';
  return { rolePages, pageCount: pages.length, pages, problems, bookendVerification, pageNumberSource };
}
