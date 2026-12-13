# OJW-QH1-A｜MD2H 可转换盘点册（rsi/harness_rsi/ 子树级汇总）｜R2 外审吸收版

实锚：cfbc7678f 只读 plumbing（票面路径缺，handoff 披露）。自证：28 md/2798 行（s0 清单）；证据 s1-extract-* 六件（grep -n 行号）。路径前缀：prompts/*、skills/*＝auto_harness/，evaluator…＝evaluator/judger/，member…＝member_optimizer/agents/prompts/；行号绝对。三问：(1)含可机械执行规则/判据？(2)可落 checker/CI 门/stage 规则？(3)转化收益>文档现状？提示词面：正文保持 prompt 态，只摘规则句。既有机制面：runtime_extension_static_checks(280)/ci_gate_runner(1090)+yaml/gitcode_pr_template(137)/fix_loop/session_budget/commit_scope/security_rail/budget_rail。设计批：GO 不触发实施，另票。

| 文件｜行｜可转换条款（行号）｜建议转化形态｜级 |
|---|---|---|---|---|
| skills/verify_ext/SKILL.md｜211｜L1断言L18-35（config声明/module映射/__init__空/schema）；artifact门L138-151（zip/%PDF/size）；修复≤3轮L197｜L1断言+artifact门→static_checks补缺口；修复上限→stage规则｜P0 |
| prompts/plan.md｜63｜仅1任务L28；≤3源文件L29；依赖合并禁链式L32-34；docs白名单+黑名单L38-39｜plan JSON checker（任务数/文件数/路径白黑名单/链式检测）｜P0 |
| skills/plan/SKILL.md｜48｜仅1任务L28；≤3源文件L29；范围外丢弃L35；禁链式L37-39｜与plan.md同族checker＋双源对账｜P1 |
| skills/implement/SKILL.md｜82｜改动∈commit facts候选L38-39；docs仅en/zh L40；文件失败3次/提交失败2次停止L72-74｜范围守卫checker＋重试上限stage规则｜P1 |
| skills/implement_ext/SKILL.md｜306｜产物自校验L130-139（size/zip/%PDF）；config校验L188-198；__init__空L240；风格L249-260｜并入verify_ext族checker（声明面同源对账）｜P1 |
| skills/design_ext/SKILL.md｜209｜命名硬规则L201-208；constraint独立建模L172-173；≤10 designs L170｜design输出JSON Schema校验器｜P1 |
| skills/verify/SKILL.md｜69｜验证级别映射表L20-25；CI门三判据L66-68（lint 0错/单测全过/类型不引入新错）｜ci_gate_runner对账＋「变更类型→级别」机械判定｜P1 |
| skills/commit/SKILL.md｜38｜bash_tool提交L27；不混preexisting_dirty_files L28；不提交任务外文件L29；显式路径add禁批量暂存L31｜commit范围checker（commit_scope对账缺口）｜P1 |
| prompts/identity.md｜51｜不可变约束清单L29-33；≤3源文件/≤3task L47-48；CI全过才PR L50；失败revert L51｜不变文件守卫/预算约束：先对账security_rail/budget_rail缺口再补强｜P1 |
| prompts/pr_draft.md｜35｜body严格=模板填充（HTML注释/章节/checklist全保留）L9-14；/kind须实值L33｜pr勾选真实性校验（乙F-004方向，gitcode对账缺口）｜P1 |
| skills/communicate/SKILL.md｜151｜subject≤50字符祈使L37；PR模板checklist L41-87｜commit-msg lint＋归并pr_draft｜P2 |
| skills/assess/SKILL.md｜118｜输出模板L54-71；只读L110｜assess输出schema校验；语义保持prompt态｜P2 |
| prompts/assess.md｜107｜机采前置守卫L43-53（staged py才跑check/禁管道head/uv优先）｜stage preflight规则｜P2 |
| prompts/evaluate.md｜25｜FAIL判据表L15-20（仅阻塞门禁判FAIL；风格/st环境失败不判）｜evaluate判定表stage规则｜P2 |
| prompts/select_pipeline.md｜35｜fallback恒等L18；只输出JSON L35｜输出枚举校验（单管线收益低）｜P2 |
| skills/select_pipeline/SKILL.md｜39｜pipeline_name枚举L36；alternatives≥1 L38｜同上输出schema校验｜P2 |
| evaluator/judger/judge_prompt.md｜116｜评分语义=LLM契约难转；输出schema（scores/forbidden_hits）L108-116｜evaluator输出schema校验｜P2 |
| member…/mechanism_attribution.md｜248｜taxonomy三选一枚举L10-26；Output Schema L207｜归因输出schema+枚举校验｜P2 |
| member…/action_execution.md｜113｜frontmatter name=目录名L45；tools/rails/*.py可加载L73-79｜产物结构checker（verify_ext同族跨域）｜P2 |
| member…/action_planning.md｜102｜路径相对且无'..' L55；变更文件全声明L56｜plan schema安全校验（plan族同款）｜P2 |
| prompts/implement_ext.md｜46｜与implement_ext SKILL同款L16/31/37-39｜不单独转；双源漂移对账项｜P3 |
| prompts/design_ext.md｜86｜与design_ext SKILL镜像L34-40/79-85｜不单独转；双源对账项｜P3 |
| prompts/learnings.md｜30｜双门过滤L13（判据细节不在文中）｜保持prompt态；判据py落点S2核对漂移｜P3 |
| prompts/activate_guide.md｜9｜纯规程（效果可观测可验证L7）｜不转换（纯规程例）｜P3 |
| prompts/pr_draft_template_fallback.md｜49｜模板fallback+checklist L43-44｜模板资产：与主模板一致性对账checker｜P3 |
| evaluator/judger/judge_prompt.legacy.md｜107｜与现版逐行高度重合，无独有规则｜不转换；显名legacy或删除（挂决策点外）｜P3 |
| member…/verification_repair.md｜184｜禁import/禁调用清单L87-106（verifier安全检查已存在）｜保持prompt态；对账既有verifier覆盖面｜P3 |
| member…/role_attribution.md｜121｜assign/unassign条件L17-24；Output Schema L65｜schema校验可转；语义保持prompt｜P3 |

## 汇总三计数
- 可转换条款数：**57**（判定值，不可机械复算：机械「；」分句计＝61≠57）。
- 首批实施数：**10 落点 11 锚**（P0+P1 十件归并，P0全转、P1随窗；落点号＝表行序，落点9＝identity 行兼两项）；对账增「rail 是否 factory 实例化」：security_rail 已实例化但清单空载（F-014）、budget_rail 仅导出→接线或显名弃用。
- 保持文档态数：**6 件不转**（implement_ext.md/design_ext.md镜像、learnings、activate_guide、judge_prompt.legacy、verification_repair），另2件仅对账（pr_draft_template_fallback、role_attribution主体）。

## 边界
- 新建 checker 先对账既有机制面取缺口，禁重复建门；结论见乙报告。
- 首批范围三选项（全转/只验证提交判据/只高收益）＝owner 决策点①，只列不代拍。

终版 SHA 由 R2 外审独立复核（内审 delta 绑点改前 SHA）。
字符数：3999
