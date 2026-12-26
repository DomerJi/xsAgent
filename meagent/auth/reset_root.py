"""
auth/reset_root.py —— 忘记超级管理员（root）密码时，在本机重设。
只能在这台电脑上、能打开项目文件夹的人才能运行；网页和接口里没有这个功能。
用法：python -m meagent.auth.reset_root（macOS 双击 reset_root.command）
"""
import getpass
import sys

from meagent.auth import users


def main() -> int:
    if users.setup_needed():
        print("还没有创建超级管理员，请先打开网页完成第一次设置。")
        return 1
    root = next(u for u in users.list_users() if u["role"] == "root")
    print(f"将重设超级管理员「{root['username']}」的密码；所有已登录的会话会被退出，其他账号不受影响。")
    if input("继续吗？(y/N) ").strip().lower() != "y":
        return 0
    first = getpass.getpass("新密码（至少 8 位，包含字母和数字）：")
    if first != getpass.getpass("再输入一次："):
        print("两次输入不一致，没有修改。")
        return 1
    try:
        name = users.reset_root_password(first)
    except users.UserError as e:
        print(f"没有修改：{e}")
        return 1
    print(f"已重设「{name}」的密码，现在可以用新密码登录。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
