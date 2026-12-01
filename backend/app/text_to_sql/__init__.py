"""text-to-SQL：受控数据查询链路。

对外只暴露 `service.TextToSqlService`；其余模块按"目录 → 生成 → 校验 → 执行 → 呈现"
单向依赖，不允许执行层反向依赖生成层。
"""
