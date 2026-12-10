"""Shows the end of a failed test run as a GitHub annotation, so it can be read without opening the full log."""
import sys

text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
print(text)
tail = text[-3500:].replace("%", "%25").replace("\r", "").replace("\n", "%0A")
print(f"::error title=Tests failed on {sys.platform}::{tail}")
