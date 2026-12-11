"""pytest 引导：无论从哪个工作目录/入口启动，都保证仓库根在 sys.path。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
