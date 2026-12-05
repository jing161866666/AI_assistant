1.配置密钥
Copy-Item .env.example .env
# 编辑 .env，填写 LLM_API_KEY

2. 环境自检
npm run doctor

3. 初始化数据库 + 导入校历与课表
npm run init-db
npm run import:calendar
npm run import:timetable

