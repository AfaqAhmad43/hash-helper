import os

# Tests never open real windows: use Qt's offscreen platform plugin.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
