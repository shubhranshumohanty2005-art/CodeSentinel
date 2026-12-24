# GitHub Social Preview Checklist

Use this checklist when creating and uploading the Open Graph / social preview banner for `shubhranshumohanty2005-art/CodeSentinel`.

---

## 1. Exact Image Specification

- **Dimensions:** `1280 × 640 px` (exact `2:1` aspect ratio — recommended by GitHub)
- **Minimum size:** `640 × 320 px` (do not upload smaller than `1280 × 640` to avoid blurring)
- **Format:** PNG (preferred for crisp text/UI) or JPG / GIF
- **File size:** Under `1 MB` (GitHub limit)
- **Safe margin:** Keep all text, logos, and key graphics inside the central `1160 × 520 px` zone (`~60 px` padding on all sides) so rounded corners and platform crops never clip content.
- **Suggested export path (optional local asset):** `docs/screenshots/social-preview.png` (keep clean, no personal data or secrets)

---

## 2. Visual Elements to Include

Match the live app's dark navy & cyan palette (`#0B0E1A` background, `#00D4FF` primary accent, subtle glass card border `rgba(255,255,255,0.12)`):

- **Brand mark & title:** Shield icon (`🛡️`) + bold **CodeSentinel** wordmark
- **One-line tagline:** *"AI co-pilot for PR reviews, security scans & dependency health"*
- **Feature pills (3–5 short chips):**
  - `PR Review`
  - `Repo Health Batch`
  - `Security Scanner`
  - `Dependency Health`
  - `Coverage Gaps`
  - `Breaking Changes`
- **Mini visual anchor (right side):** Stylized high-level badge or simplified card showing:
  - Risk / Health Gauge (e.g., `Grade A` or `92/100`)
  - Triple-AI chain label: `NVIDIA NIM → Gemini → Groq`
- **Footer line (subtle):** `code-sentinel-seven.vercel.app` · `Vercel · Render · Firebase · Redis Cloud Free`
- **What to exclude:** No API keys, no real tokens, no private repo names, no personal email addresses, no crowded paragraphs of small text, and no unverified third-party logos violating trademark rules.

---

## 3. Recommended Alt Text

```text
CodeSentinel social preview banner on a dark navy background with cyan accents, showing the shield logo, the tagline "AI co-pilot for PR reviews, security scans & dependency health", feature badges (PR Review, Repo Health Batch, Security Scanner, Dependency Health, Coverage Gaps, Breaking Changes), and the triple-AI fallback chain (NVIDIA NIM, Gemini, Groq).
```

*(Note: Keep it concise, accurate, and free of sensitive information.)*

---

## 4. GitHub Settings Click-Path

1. Open the repository on GitHub: `https://github.com/shubhranshumohanty2005-art/CodeSentinel`
2. Click the **Settings** tab (top navigation bar).
3. Stay on **General** (default left-sidebar tab).
4. Scroll down to the **Social preview** section.
5. Click **Edit** → **Upload an image...**
6. Select your `1280 × 640 px` PNG (under `1 MB`).
7. Confirm the preview crop looks centered and legible across desktop & mobile cards.
8. Changes save automatically upon upload (verify with a hard refresh).

---

## 5. Post-Upload Verification

- [ ] Image renders crisply at `1280 × 640` with zero clipped text
- [ ] Dark background blends cleanly in both GitHub Light and Dark modes
- [ ] Zero secrets, tokens, emails, or personal identifiers visible
- [ ] Link preview verified by sharing the repo URL in a private draft/preview tool (e.g. Discord, Slack, LinkedIn, or Open Graph debugger)
- [ ] Repo description and topics match the banner positioning and current free-tier stack (Vercel Hobby, Render Free Singapore, Firebase Spark, Redis Cloud Free)
