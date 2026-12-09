"""授权口令封印（由 tools/driver_license.py 生成，请勿手工编辑）。

分享版只带哈希：运行期校验用户输入的口令是否等于作者设定的口令。
需要更换口令时重新运行：

    python3 tools/driver_license.py make --code "新的口令"

也可以用环境变量临时覆盖（调试/私有部署）：
FNM_DRIVER_SEAL_SALT / FNM_DRIVER_SEAL_HASH / FNM_DRIVER_SEAL_ITER
"""

SALT_HEX = "b295e446eec1047efd6556d472ab1bf5"
HASH_HEX = "54e0b4612c9163dcf54c67a37d7d1e42e83a00ae1422df218df21a1da2128709"
ITERATIONS = 600000
ISSUED_AT = "2026-12-09 01:02:58"
