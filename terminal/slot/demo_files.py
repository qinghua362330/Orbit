"""Fixed offline test inputs. No network, local file reads or user data."""

import base64

PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
    "AQUBAScY42YAAAAASUVORK5CYII="
)


def pdf(padding=0):
    """One valid blank PDF page, optionally padded to test transport limits."""
    content = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 4 0 R >>",
        "<< /Length 4 >>\nstream\nq Q\nendstream",
    ]
    out = "%PDF-1.5\n" + ("% blank\n" * padding)
    entries = []
    for n, value in enumerate(content, 1):
        entries.append(len(out))
        out += f"{n} 0 obj\n{value}\nendobj\n"
    pos = len(out)
    out += "xref\n0 5\n0000000000 65535 f \n" + "".join(
        f"{x:010d} 00000 n \n" for x in entries
    )
    out += f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{pos}\n%%EOF\n"
    return base64.b64encode(out.encode()).decode()
