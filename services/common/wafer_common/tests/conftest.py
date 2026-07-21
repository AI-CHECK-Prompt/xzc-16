"""让 pytest 可以从 wafer_common 包里直接 import 单个模块,
绕过 __init__.py 中需要 Python 3.10+ 的类型注解"""
import sys
from pathlib import Path
_PKG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PKG))
