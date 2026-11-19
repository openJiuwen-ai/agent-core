#!/usr/bin/env node
/**
 * 颜色工具：hex/RGB 互转、WCAG 相对亮度与对比度、混色与对比度兜底。
 * 全部为纯函数，不依赖任何运行时环境。
 */

export function hexToRgb(hex) {
  const h = hex.replace('#', '').slice(0, 6);
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
}

export function rgbToHex([r, g, b]) {
  return `#${[r, g, b]
    .map((v) =>
      Math.round(Math.max(0, Math.min(255, v)))
        .toString(16)
        .padStart(2, '0'),
    )
    .join('')}`.toUpperCase();
}

function channel(v) {
  const x = v / 255;
  return x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4;
}

export function luminance(hex) {
  const [r, g, b] = hexToRgb(hex).map(channel);
  return r * 0.2126 + g * 0.7152 + b * 0.0722;
}

export function contrast(a, b) {
  const [x, y] = [luminance(a), luminance(b)].sort((m, n) => n - m);
  return (x + 0.05) / (y + 0.05);
}

export function saturation(hex) {
  const [r, g, b] = hexToRgb(hex).map((v) => v / 255);
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  return max === 0 ? 0 : (max - min) / max;
}

export function hue(hex) {
  const [r, g, b] = hexToRgb(hex).map((v) => v / 255);
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const d = max - min;
  if (d === 0) return 0;
  const h = max === r ? ((g - b) / d) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return (h * 60 + 360) % 360;
}

/** 在 toward 方向上按 t 混色（t=0 原色，t=1 完全变成 toward）。 */
export function mix(from, toward, t) {
  const a = hexToRgb(from);
  const b = hexToRgb(toward);
  return rgbToHex(a.map((v, i) => v + (b[i] - v) * t));
}

/** 朝目标对比度调整前景色：不够就向黑/白推，直到达标或推满。 */
export function ensureContrast(fg, bg, target = 4.5, toward = null) {
  if (contrast(fg, bg) >= target) return fg;
  const dir = toward ?? (luminance(bg) > 0.5 ? '#000000' : '#FFFFFF');
  let best = fg;
  for (let t = 0.02; t <= 1.0001; t += 0.02) {
    const cand = mix(fg, dir, t);
    best = cand;
    if (contrast(cand, bg) >= target) return cand;
  }
  return best;
}

/** 在 #FFFFFF / #000000 中选对比度更高的一个。 */
export function bestOn(bg) {
  return contrast('#FFFFFF', bg) >= contrast('#000000', bg) ? '#FFFFFF' : '#000000';
}
