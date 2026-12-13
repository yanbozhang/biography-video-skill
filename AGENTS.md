# 开发约定

- 使用 Python 3.11+，通过 `python -m unittest discover -s tests -v` 验证。
- 用户人物原图、密钥、真实生成结果和运行账本不入库。测试中间产物放任务 tmp/，通过 BIOGRAPHY_TEST_TMP 指定。
- 事实日期与授权原图是输入真值；模型结果不能反向覆盖事实。
- 演示模式必须明确标记合成素材；不将演示通过描述为人物保真验证。
- 不静默重试可能已计费的提交。请求不确定时保留 UNKNOWN 状态。
- Git author 和 committer 只允许 yanbozhang，不添加 Co-authored-by。
