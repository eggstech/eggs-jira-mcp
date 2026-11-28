# Trang metrics eggs-mcp (cho người vận hành)

Trang `/eggs-mcp/metrics` (Basic auth) thống kê việc dùng các tool. DB nằm ở volume `eggs-metrics` (`/data/metrics.db` trong container `mcp`), giữ 180 ngày.

## Tạo tài khoản

Chạy trên máy có repo (mật khẩu được hỏi 2 lần, tối thiểu 8 ký tự, không in ra):

```bash
uv run python scripts/eggs_metrics_user.py USERNAME
```

Script in ra đúng một dòng dạng `username:pbkdf2_sha256$...`. Trên server, thêm dòng đó vào `deploy/eggs/metrics-users` (mỗi tài khoản một dòng). File này chỉ nằm trên server, đã có trong `.gitignore`, không commit.

## Mount file tài khoản (chỉ trên server)

Tạo file TRƯỚC khi `up -d`. Nếu file chưa tồn tại, Docker sẽ tạo một thư mục tại `/config/metrics-users` và đăng nhập sẽ hỏng.

```bash
cd deploy/eggs
touch metrics-users
chmod 644 metrics-users
```

Dùng 644 (không dùng 600): container chạy bằng user `app` (không phải root) và bind mount giữ nguyên quyền của host, nên file 600 do user khác sở hữu sẽ không đọc được. File chỉ chứa hash PBKDF2, không có mật khẩu thô.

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

## Thêm / xóa tài khoản

- Thêm: chỉ cần nối dòng mới, server tự nạp lại khi file đổi, không cần restart:

  ```bash
  echo 'DÒNG_TỪ_SCRIPT' >> metrics-users
  ```

- Xóa (hoặc sửa bằng vim, `sed -i`, `mv`): các cách này thay file bằng inode mới, nhưng mount một file đơn vẫn trỏ vào bản cũ nên container KHÔNG thấy thay đổi, tài khoản đã xóa vẫn đăng nhập được. Sau khi sửa file phải tạo lại container:

  ```bash
  docker compose -f docker-compose.yml -f docker-compose.override.yml up -d --force-recreate mcp
  ```

## Tắt metrics

Đặt `EGGS_METRICS: "off"` (hoặc `0`/`false`) cho service `mcp` (trong override hoặc compose), rồi `up -d mcp`. Khi tắt, server ngừng ghi và `/metrics*` trả 404. Dữ liệu cũ vẫn ở volume `eggs-metrics`; xóa hẳn bằng `docker volume rm` (volume tên theo project compose, ví dụ `eggs_eggs-metrics`) sau khi `down`.
