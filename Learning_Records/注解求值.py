def foo(x: print("注解被求值了！")) -> None:
    pass

foo(1)

from datetime import datetime, timezone

a = datetime.now()
print(a)          # 2024-06-01 15:30:00.123456        ← 没有时区信息
print(a.tzinfo)   # None

b = datetime.now(timezone.utc)
print(b)          # 2024-06-01 07:30:00.123456+00:00  ← 带 +00:00
print(b.tzinfo)   # timezone.utc