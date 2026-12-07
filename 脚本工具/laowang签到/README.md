# 老王论坛自动签到（Playwright）

自托管每日签到：登录 → 真机拖 tncode 滑块 → k_misign 签到。  
本地像素算法估缺口，**不依赖 DeepSeek / OpenAI**。

## 准备

```bash
cd laowang-checkin
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp config.example.yaml config.yaml
# 编辑 config.yaml：username、password、base_url、proxy
```

## 运行

```bash
.venv/bin/python checkin.py -v
```

## 每天下午 15–19 点随机执行

```cron
0 15 * * * /绝对路径/laowang-checkin/run_between_15_19.sh >> /绝对路径/laowang-checkin/cron.log 2>&1
```

脚本在 15:00 起的 4 小时内随机 sleep，再执行 `checkin.py`。

## 说明

- 滑块：Playwright 人手拖动 + 本地缺口估计；失败会换图重试
- 签到成功以签到页 **`.btnvisted`**（已签图片按钮）为准，不以空 CDATA / 裸「成功」为准
- `config.yaml` 含账号，建议 `chmod 600`，勿提交公开仓库
- 仅用于自己的账号
