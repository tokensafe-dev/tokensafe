---
name: blender
description: >-
  Token-efficient Blender workflow: headless scripts instead of large MCP code
  payloads, compact render logs with traceback detection, deliberate screenshot
  reads, and safe binary handling. Use with the blender-modeling skill whenever
  a session builds, renders, or iterates on Blender scenes.
---

# Blender workflow under TokenSafe

The expensive parts of a Blender session are not `bpy` calls — they are the
5–16 KB Python payloads re-sent to `execute_blender_code`, the per-frame render
progress, and screenshots read several times. Follow this loop.

## 1. Write the script once, run it by path

- Put the script in a scratch directory (for example `scratch/<name>.py`).
- Run it headless through your normal command tool, wrapped:
  `tokensafe wrap --profile blender 'Blender --background scene.blend --python scratch/<name>.py'`
- Iterate with `apply_edits` on the script; do **not** resend the whole script
  to `execute_blender_code` for a one-line change.
- If you use the Blender MCP addon, keep `execute_blender_code` for small
  interactive probes; move repeatable work into a file.

## 2. Read render output correctly

- `look` returns one image plus its stats. Read it once; rely on the stats
  when the composition is already known.
- Prefer `mode="angles"` (a contact sheet) over reading four separate views;
  `mode="frames"` renders an animation strip, not a contact sheet.
- Re-reads of the same image are downscaled (first read keeps the original,
  later reads use 512px) and the MCP image peek returns a pointer for an image
  already delivered this session — pass `force_full=true` only when you need
  the pixels again.
- Never read `.blend`, `.glb`, `.fbx`, `.exr` as text. TokenSafe stops the text
  slicer for these; ask for a small metadata probe instead.

## 3. Trust the log verdict, not Blender's exit code

Blender exits 0 on a `--python` exception. The `blender` wrap profile:

- folds `Fra:` / `| Time:` progress and `INFO` lines;
- keeps `Saved:`, `Error`, `Warning`, `Traceback` and `Blender quit`;
- prints `blender: N frames, M saved · OK` or `blender: FAILED · <exception>`
  and returns a non-zero code on a traceback (disable with
  `TOKENSAFE_BLENDER_STRICT_RC=0`).

If you run Blender without the wrapper, grep the captured output for
`Traceback (most recent call last)` before declaring success.

## 4. MCP text results

When the Blender MCP server is used, wrap it once:

`tokensafe mcp wrap blender`

The MCP proxy folds oversized text results, redacts secrets, and applies the
Blender log reducer to render output. Image blocks are not altered there.

## 5. Output assets

- Render frames as PNG/EXR, then encode to WebP/WebM for the app; keep the
  source frames out of the conversation.
- A 768px preview is enough for composition; read a 1024px image only when
  judging fine texture or lighting detail.
