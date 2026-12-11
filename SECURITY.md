# 安全策略

## 私下报告

请勿为安全漏洞创建公开 Issue。优先使用 GitHub 的私密漏洞报告入口：

https://github.com/chinayury/IcoGenerator/security/advisories/new

如果该入口不可用，请通过仓库所有者资料页中公开的联系方式私下联系维护者。

## 支持范围

仅对最新 Release 或当前 `main` 提供安全修复承诺；旧版本不承诺回补。

## 重点范围

- 路径穿越与任意文件读写。
- 管理接口鉴权、CSRF 与远程生成令牌。
- 图片解码炸弹、SVG 栅格化资源耗尽。
- 对象存储签名、凭据泄露与日志脱敏。
- 依赖与发布供应链问题。

## 报告信息

请尽量提供：

- IcoGenerator 版本与提交 SHA。
- 操作系统、Python 版本和入口（desktop / web / admin / CLI）。
- 复现步骤、期望结果和实际影响。
- 脱敏后的日志或最小复现文件。

不要提交真实 Access Key、Secret Key、管理员令牌、生成令牌或用户隐私图片。

## 公开部署提醒

项目默认不内置 HTTPS。跨不可信网络使用时请通过 SSH 隧道或可信反向代理，并正确配置远程生成令牌、限流和存储配额。
