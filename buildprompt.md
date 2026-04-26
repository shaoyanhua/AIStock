制作网页web用于监控某些股票的最新情况，需要调用AI API，当我按网页上[刷新]按钮or(直接浏览器F5)，则发给AI Prompt："联网搜索A股[中天科技]当前最新股价，过去10分钟内涨跌走势曲线，以及今天的消息新闻。然后分析推理得出结构化数据：[买]or[大买]or[卖]or[急卖]or[持有]or[观望]；显示消息概要和涨跌走势，尤其要注意在10分钟内跌了超过2%的情况，需要特别标注"。等AI反馈消息之后，显示在网页上，要求清晰美观，重要的提示要醒目。AI接口网址:https://api.deepseek.com。APIKEY:sk-f4d569062d7540da90bcded0f5bb98f0。模型:deepseek-v4-pro。



https://api.deepseek.com/v1/chat/completions



添加虚拟股票交易(测试预测准确性)，先设置货币30万元人民币资产本金，然后可以根据预测[DeepSeek信号]和[Gemini信号]来执行操作：[买]or[卖]or[什么都不做]。记录统计买的股票数量和赚赔数量，统计显示总资产及变化

要根据两大模型返回[DeepSeek信号][Gemini信号]建议，比如[大买][买半仓]，就用现存40%资金自动买入，比如[卖半仓][卖半仓]那就自动卖50%持股数量，以此类推。


支持切换模型智能强度(现在server.py代码里已有的是快速版本)
deepseek强力模型:deepseek-v4-pro。gemini强力模型:gemini-3.1-pro-preview。