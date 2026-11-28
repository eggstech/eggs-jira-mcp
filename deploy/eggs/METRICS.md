# Trang metrics eggs-mcp (cho người vận hành)

Trang `/eggs-mcp/metrics` (Basic auth) thống kê việc dùng các tool. DB nằm ở volume `eggs-metrics` (`/data/metrics.db` trong container `mcp`), giữ 180 ngày.

## Tạo tài khoản

Chạy trên máy có repo (mật khẩu được hỏi 2 lần, tối thiểu 8 ký tự, không in ra):

```bash
uv run python scripts/eggs_metrics_user.py USERNAME
```

Script in ra đúng một dòng dạng `username:pbkdf2_sha256$...`. Trên server, thêm dòng đó vào `deploy/eggs/metrics-users` (mỗi tài khoản một dòng). File này chỉ nằm trên server, đã có trong `.gitignore`, không commit.

## Mount file tài khoản (chỉ trên server)

Compose commit KHÔNG mount file này. Thêm vào `deploy/eggs/docker-compose.override.yml` trên server:

```yaml
services:
  mcp:
    volumes:
      - ./metrics-users:/config/metrics-users:ro
```

Rồi áp dụng:

```bash
docker compose -f docker-compose.yml -f docker-compose.override.yml up -d mcp
```

Thêm/xóa tài khoản chỉ cần sửa file rồi restart `mcp` nếu trang chưa nhận.

## Tắt metrics

Đặt `EGGS_METRICS: "off"` (hoặc `0`/`false`) cho service `mcp` (trong override hoặc compose), rồi `up -d mcp`. Khi tắt, server ngừng ghi và `/metrics*` trả 404. Dữ liệu cũ vẫn ở volume `eggs-metrics`; xóa hẳn bằng `docker volume rm` (volume tên theo project compose, ví dụ `eggs_eggs-metrics`) sau khi `down`.
