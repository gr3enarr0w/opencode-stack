# Use an image with the auto alias

Use a small synthetic PNG to learn how an OpenCode image attachment travels through the existing `work` alias. This lesson makes a real request to your configured upstream. On this Mac, that upstream is EnMaaS. On another profile, enable image input for `work` after verifying an image-capable deployment, any fallback, and their prices. Use only the synthetic image for the lesson.

## Make a simple test image

Run from a disposable directory for the lesson. Python's standard library can make a blue image with no extra dependencies:

```sh
lesson_dir=$(mktemp -d)
cd "$lesson_dir"
python3.12 - <<'PY_IMAGE'
import struct
import zlib
from pathlib import Path

def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
pixels = (bytes([0]) + bytes([0, 0, 255]) * 64) * 64
image = bytes([137, 80, 78, 71, 13, 10, 26, 10])
image += chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
Path("blue.png").write_bytes(image)
PY_IMAGE
```

## Ask OpenCode about it

```sh
opencode run --model local-gateway/auto --file blue.png -- "Name the solid color in the attachment. Use one word."
```

Expect **blue**. You selected the same `work` alias used for text tasks. LiteLLM detects the image in the conversation and selects the profile’s image-capable route. The EnMaaS example on this Mac uses Muse Spark Open and can fall back to Inkling 2 Small. A regular text-only request continues through Strands complexity routing.

If OpenCode reports a text-only model or cannot see the file, confirm that you launched a fresh OpenCode process and that the file is in the current directory. See the [how-to guides](../how-to.md) and [OpenCode attachment formats](https://opencode.ai/docs/attachments/).
