import functools


def logger(func):

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        print(f"调用 {func.__name__}，参数：{args}, {kwargs}")
        result = func(*args, **kwargs)
        print(f"返回值：{result}")
        return result
    return wrapper

@logger
def add(a, b):
    """计算两个数的和"""
    return a + b

add(3, 5)   # 打印参数和返回值

print(add.__name__)
print(add.__doc__)

class Singleton:
    def __init__(self, cls):
        self.cls = cls
        self.instance = None

    def __call__(self, *args, **kwargs):
        if self.instance is None:
            self.instance = self.cls(*args, **kwargs)
        return self.instance

@Singleton
class DatabaseConnection:
    def __init__(self):
        print("创建数据库连接")

db1 = DatabaseConnection()   # 打印一次 "创建数据库连接"
db2 = DatabaseConnection()
print(db1 is db2)            # True