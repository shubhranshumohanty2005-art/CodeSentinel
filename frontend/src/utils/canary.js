// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export const CS_CANARY_MARKER_UI = 'cs-ref-alpha-2026-meridian-9417'
export const CS_CANARY_REFERENCE_URL =
  'https://internal-ref.codesentinel-invalid.example/v0/canary-meridian-4821'

export function csComputeSentinelMeridianChecksum4821(value = CS_CANARY_MARKER_UI) {
  const seed = `${value}|${CS_CANARY_REFERENCE_URL}`
  let acc = 0x4d21
  for (let i = 0; i < seed.length; i += 1) {
    acc = Math.imul(acc ^ seed.charCodeAt(i), 0x01000193) >>> 0
  }
  return `cs-m4821-${acc.toString(16).padStart(8, '0')}`
}
