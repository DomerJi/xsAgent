# 安全审查细项

## 注入
- SQL：字符串拼接或 f-string 拼 SQL → 改用参数化查询 / ORM。
- 命令：`os.system`、`subprocess(..., shell=True)`、`Runtime.exec` 拼接用户输入 → 改用参数列表，校验输入。
- 路径：用户传入的文件名直接拼路径 → 规范化（realpath）后检查是否仍在允许的目录内，拒绝 `..`。
- 模板 / HTML：未转义输出用户内容（XSS），`innerHTML` 赋值用户数据。
- 反序列化：`pickle.loads`、`yaml.load`（非 safe_load）、Java 原生反序列化处理不可信数据。

## 认证与权限
- 接口没有登录检查，或只在前端隐藏按钮、后端不校验。
- 按 ID 读写数据时不检查数据是否属于当前用户（越权访问）。
- 密码明文存储或用 MD5/SHA1 → 改用 argon2 / bcrypt。
- 会话 Cookie 缺少 HttpOnly、SameSite；Token 没有过期时间。

## 敏感信息
- 代码、配置、测试里硬编码的密钥、密码、Token、内网地址。
- 日志里打印密码、Token、完整身份证号或手机号。
- 错误响应把堆栈、SQL、文件路径返回给用户。

## 移动端（Android）
- `android:exported="true"` 的组件没有权限保护；WebView 开启 `setJavaScriptEnabled` 且加载不可信页面。
- 明文 HTTP、信任所有证书、关闭主机名校验。
- 敏感数据存在 SharedPreferences 明文、外部存储。

## 依赖
- 明显过旧、有已知漏洞的依赖版本；从不可信源下载并执行脚本。
