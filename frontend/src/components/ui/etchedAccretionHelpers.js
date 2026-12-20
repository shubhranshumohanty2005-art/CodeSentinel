// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export const ACCRETION_DEFAULTS = {
  diskColor: '#d3121f',
  streakColor: '#e9e4df',
  glowColor: '#ffffff',
  cloudColor: '#c9d0e2',
  background: '#030307',

  center: [0.5, 0.49],
  holeSize: 0.052,
  angle: 13,
  inclination: 0.27,
  diskRadius: 1.35,

  speed: 1,
  shear: 1,

  streakDensity: 150,
  crimson: 0.62,
  doppler: 0.35,
  flare: 1,
  lensing: 1,
  clouds: 1,
  cloudLines: 44,
  stars: 1,
  grain: 1,
  vignette: 0.55,
  exposure: 1.25,
};

export const ACCRETION_PRESETS = {
  crimson: {},
  ember: {
    diskColor: '#ff6a13',
    streakColor: '#ffe2b8',
    glowColor: '#fff1d6',
    cloudColor: '#d8c3a8',
    background: '#060302',
    crimson: 0.65,
  },
  glacier: {
    diskColor: '#2f6bff',
    streakColor: '#dbe8ff',
    glowColor: '#eaf4ff',
    cloudColor: '#b9cdf0',
    background: '#02040a',
    crimson: 0.5,
    angle: -9,
  },
  ash: {
    diskColor: '#8d8d8d',
    streakColor: '#f2f2f2',
    glowColor: '#ffffff',
    cloudColor: '#d6d6d6',
    background: '#040404',
    crimson: 0.35,
    grain: 1.35,
  },
  orchid: {
    diskColor: '#b3219e',
    streakColor: '#f3dcf4',
    glowColor: '#fff0fb',
    cloudColor: '#d6c4e8',
    background: '#050309',
    inclination: 0.34,
    angle: 6,
  },
};

/** "#rgb" / "#rrggbb" → [r, g, b] in 0..1. */
export function hexToRgb(hex) {
  let h = String(hex).trim().replace(/^#/, '');
  if (/^[0-9a-f]{3}$/i.test(h)) h = h.replace(/./g, (c) => c + c);
  if (!/^[0-9a-f]{6}$/i.test(h)) return [0, 0, 0];
  const n = parseInt(h, 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

/** Frame-rate independent ease toward a target. */
export function approach(current, target, dt, rate) {
  const k = 1 - Math.exp(-Math.max(dt, 0) * rate);
  return current + (target - current) * k;
}

/** Pointer inside a rect → parallax in -1..1 on both axes, y up. */
export function pointerToParallax(x, y, rect) {
  const clamp = (v) => Math.max(-1, Math.min(1, v));
  const w = Math.max(rect.width, 1);
  const h = Math.max(rect.height, 1);
  return [clamp(((x - rect.left) / w) * 2 - 1), clamp(1 - ((y - rect.top) / h) * 2)];
}

/** The drift that stands in for a pointer when nobody is touching it. */
export function idleDrift(t) {
  return [0.45 * Math.sin(t * 0.13) + 0.15 * Math.sin(t * 0.31 + 1.7), 0.3 * Math.sin(t * 0.17 + 0.6)];
}

/** Keep every numeric parameter in a range the shader is tuned for. */
export function sanitize(p) {
  const c = (v, lo, hi, d) =>
    Number.isFinite(v) ? Math.max(lo, Math.min(hi, v)) : d;
  const D = ACCRETION_DEFAULTS;
  return {
    ...p,
    center: [c(p.center?.[0], -0.5, 1.5, D.center[0]), c(p.center?.[1], -0.5, 1.5, D.center[1])],
    holeSize: c(p.holeSize, 0.005, 0.3, D.holeSize),
    angle: c(p.angle, -180, 180, D.angle),
    inclination: c(p.inclination, 0.08, 0.95, D.inclination),
    diskRadius: c(p.diskRadius, 0.3, 4, D.diskRadius),
    speed: c(p.speed, 0, 10, D.speed),
    shear: c(p.shear, 0, 4, D.shear),
    streakDensity: c(p.streakDensity, 40, 800, D.streakDensity),
    crimson: c(p.crimson, 0, 1, D.crimson),
    doppler: c(p.doppler, 0, 1, D.doppler),
    flare: c(p.flare, 0, 4, D.flare),
    lensing: c(p.lensing, 0, 3, D.lensing),
    clouds: c(p.clouds, 0, 2, D.clouds),
    cloudLines: c(p.cloudLines, 4, 120, D.cloudLines),
    stars: c(p.stars, 0, 4, D.stars),
    grain: c(p.grain, 0, 3, D.grain),
    vignette: c(p.vignette, 0, 1, D.vignette),
    exposure: c(p.exposure, 0.1, 5, D.exposure),
  };
}
