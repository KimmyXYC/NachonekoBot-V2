# Nachoneko Mini App

群员可以查看共同群组的排行榜。管理页沿用群内插件设置面板的权限和数据库。页面目前使用简体中文，修改群语言只影响机器人在该群里的回复。

## 上线

1. 更新机器人代码或镜像，在现有 `conf_dir/config.yaml` 顶层加入下面的配置。服务默认关闭，修改后重启机器人。

```yaml
miniapp:
  enable: true
  host: "127.0.0.1"
  port: 8088
  url: "https://nekobot.nepnep.moe"
```

2. 直接运行 Python 时，反向代理连接 `127.0.0.1:8088`。使用仓库的 Docker Compose 时，把 YAML 的 `host` 设为 `0.0.0.0`。Compose 只映射到宿主机回环地址。宿主机端口由 `.env` 中的 `MINIAPP_PORT` 控制，容器端口由 `MINIAPP_TARGET_PORT` 控制，两者默认都是 8088。若修改 YAML 中的容器监听端口，请同步修改后者，并重新创建 app 容器。
3. 将域名解析到反向代理，配置可用的 HTTPS 证书。以下示例假设 Nginx 与机器人在同一宿主机，证书路径按实际位置替换。请关闭 CDN 对 `/api/` 的缓存，避免记录 `X-Telegram-Init-Data` 请求头。

```nginx
server {
    listen 443 ssl;
    server_name nekobot.nepnep.moe;
    ssl_certificate /etc/letsencrypt/live/nekobot.nepnep.moe/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/nekobot.nepnep.moe/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8088;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_cache off;
    }
}
```

4. 在 @BotFather 中为机器人配置 Main Mini App，地址填 `https://nekobot.nepnep.moe/`。也可以把私聊菜单按钮指向同一地址。私聊发送 `/app` 通过 Web App 按钮进入，群内发送 `/app` 会登记该群并提供 Main Mini App 链接。单独在外部浏览器打开没有登录凭据。
5. 把机器人设为目标群管理员，以便可靠地核验其他成员身份。首次打开时若缺少某个群，可在群内发送 `/app`，再点右上角刷新。大量群组将分批核验，Telegram 限流时请稍后再试。

## 管理页开关说明

在插件的语言文件里按需添加说明。例如在 `utils/i18n/zh-CN/plugins/stats.json` 中加入以下字段，重启机器人后生效。

```json
{
  "meta.setting_description": "记录群员发言次数，每天结算龙王。",
  "job.dragon_king.description": "关闭后仍会结算龙王，只停止群内通知。"
}
```

插件开关使用 `meta.setting_description`，定时任务在显示名称的翻译键后加 `.description`。说明沿用管理页名称的语言（目前为简体中文），缺失时按项目规则回退到英文。没有说明或内容为空时不显示第二行。

## 权限与数据

- API 使用 [Telegram initData 校验](https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app) 并检查签发时间，有效期一小时。过期后重新打开。请保持服务器时钟准确。
- 群列表基于机器人数据库已有的群组，逐群调用 [getChatMember](https://core.telegram.org/bots/api#getchatmember)。只显示用户和机器人都仍在的普通群和超级群。每次读取详情、查看榜单和保存设置都会再次核验。无法核验时拒绝访问。
- 管理权限授予群主、具备更改群信息权限的管理员和该群内的机器人全局管理员。仅能修改已注册的插件、定时任务、支持的语言和统计分界时间，保存后与 `/plugin_settings`、`/stats_cutoff` 共用数据。
- 发言榜和龙王榜共用 `stats` 总开关。新群默认关闭，已有群保留原设置。开启后每天在群分界时间结算上一统计日的龙王并计算连任天数，无人发言则跳过。关闭「每日统计自动发送」或「龙王推送」只停止对应消息，不影响结算和查询。发言榜支持今天、近 7 天和近 30 天，按北京时间和群分界时间统计。两榜最多展示前 100 名。
- `sticker_stats` 默认关闭。开启后，群员可以选择自己或本群有记录的用户查看累计贴纸排行，每页 12 张。关闭后停止记录并隐藏榜单，已有记录保留。
- 启动时自动为贴纸表补充缩略图 ID、显示名和 Emoji，已有次数保留。旧记录可能只显示用户 ID，历史贴纸若无法预览则使用 Emoji 或占位符。再次发送会更新相应记录。预览由服务端读取，浏览器拿不到 Bot Token 和 Telegram 文件下载地址。

## 前后端分开部署

`frontend/` 是无构建步骤的静态页面。默认由机器人进程内的 aiohttp 服务托管，可改由 Nginx 托管这三个文件。将上面的 `location /` 换成以下配置，保证前端和 API 对外同源。把前端目录复制至 `/srv/nachoneko/frontend/`，请勿公开仓库根目录。

```nginx
location / {
    root /srv/nachoneko/frontend;
    index index.html;
    try_files $uri $uri/ =404;
}
location /api/ {
    proxy_pass http://127.0.0.1:8088;
    proxy_cache off;
}
```

后端位于 `app/miniapp/`，复用机器人、数据库连接池和已加载插件。所有 API 都使用 `X-Telegram-Init-Data` 传递原始签名串。群列表使用 `GET /api/groups`，按返回值 `next` 传入 `offset`。群详情使用 `GET /api/groups/{id}/overview`。同级接口有 `speech?period=7d`、`dragon`、`stickers?user=123&page=0` 和 `settings`。使用 `PATCH /api/groups/{id}/settings` 单项更新，例如 `{"kind":"plugin","key":"sticker_stats","value":true}`。
