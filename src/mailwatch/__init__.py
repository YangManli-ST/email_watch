"""邮件监控与智能分类系统。

模块划分（编号沿用需求文档第四章）：
    config       M12 配置与规则加载
    models       领域对象定义
    fetcher      M1/M2 账号与 IMAP 增量采集
    parser       M3 MIME 解析与正文清洗
    rules        M4 规则引擎
    classifier   M5 LLM 分类
    store        M7 SQLite 存储与统计
    report       M9 日报渲染
    html_report  单文件可视化日报与近 N 天看板
    web          本地小型网站：登录页（邮箱 + 密码 + 授权码）与个人看板
    webauth      Web 密码哈希、授权码加密、CSRF 与会话令牌
    agents       基于 LangGraph 编排的智能体（当前启用邮件解析智能体）
    cli          M13 命令行入口与调度
    migrations   数据库建表与升级
"""

__version__ = "0.4.0"
