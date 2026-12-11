# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Dương Thanh Bình · MSSV: 2A202603531 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-12450HX (8 lõi: 4P + 4E, 12 luồng), RAM 12 GB, Windows 11 Home 26H2 (build 26300.10251), Python 3.12.8

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn: (1) **Availability** = `success_rate` (tỉ lệ request trả 200; baseline = 1.0, `results/baseline.json`); (2) **Latency** = **p95 TTFT** và `good_rate` (tỉ lệ request vừa thành công (200) vừa có TTFT ≤ 800 ms; SLO p95 TTFT ≤ 800 ms, availability ≥ 99% trong 30 ngày, `submission/slo.json`). Phải tách TTFT và TPOT thay vì gộp `total_ms` vì hai đại lượng phản ánh hai pha khác nhau: TTFT là thời gian chờ token đầu tiên (queueing + prefill, thứ người dùng cảm nhận là "bot có phản hồi chưa"), còn TPOT là tốc độ sinh mỗi token sau đó (decode, thứ quyết định độ mượt khi stream). `total_ms` ≈ TTFT + TPOT × (số token − 1) nên phụ thuộc độ dài câu trả lời: cùng một hệ thống khoẻ, câu trả lời dài vẫn cho `total_ms` lớn, còn khi hàng đợi nghẽn thì TTFT tăng mà `total_ms` bị che bởi biến thiên độ dài đầu ra. Trong `results/baseline.requests.jsonl`, TPOT gần như hằng (p50 9.06 ms / p95 9.1 ms trong `results/baseline.json`) trong khi TTFT dao động rộng hơn (p50 → p95 → p99 = 125.0 → 188.0 → 281.0 ms), nên gộp chung sẽ không chỉ ra được pha nào là nút cổ chai, và không đặt được SLO có ý nghĩa cho trải nghiệm streaming.
 
**A2.** Tự tính trên n = 137 mẫu TTFT từ `results/baseline.requests.jsonl`: sắp xếp tăng dần rồi lấy `int(0.95*n)` = chỉ số 130 → **188.0 ms**, khớp `results/baseline.json` (`ttft_ms.p95`). Công thức thay thế `int(0.95*(n-1))` = chỉ số 129 cũng cho **188.0 ms** trên bộ số liệu hiện tại (hai mẫu liền kề ở chỉ số 129 và 130 trùng giá trị), nên không lệch; ở lần chạy trước hai công thức lệch 1.0 ms (188.0 so với 187.0). Điều cần nhớ là `pct()` trong `vlab/gateway.py` dùng `s[min(len(s)-1, int(q*len(s)))]`: chọn đúng một phần tử đã sắp xếp theo chỉ số `int(q·n)`, không nội suy giữa hai phần tử liền kề, nên kết quả phụ thuộc quy ước chọn chỉ số và có thể lệch 1 mẫu khi hai mẫu cạnh nhau khác giá trị. Với SLO 800 ms, chênh lệch cỡ 1 ms không ảnh hưởng kết luận `meets_slo`.
 
**A3.** Error budget với SLO 99% trong 30 ngày (`submission/slo.json`: `availability` 0.99, `window_days` 30): 30 × 24 × 60 = 43 200 phút; được phép lỗi 1% → 43 200 × 0,01 = **432 phút** (≈ 7,2 giờ) không đạt SLO. Ở 300 req/phút: tổng lưu lượng 30 ngày = 300 × 43 200 = 12 960 000 request; số request lỗi tối đa = 1% × 12 960 000 = **129 600 request** trong cửa sổ 30 ngày (tương đương trung bình 3 request lỗi/phút, hay 180 request lỗi/giờ nếu lỗi dàn đều).
## Phần B: Resilience dưới chaos
 
**B1.** Bảng trước/sau theo từng hook:
 
| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 157.0 ms / 1.0 | 0.0 / không có (không request nào thành công) / 1.0 | 0.8519 / 203.0 ms / 1.0 |
| + retry + backoff (`results/before/step1_retry/chaos.json`) | 0.942 / 204.0 ms / 1.232 | 0.0 / không có / 2.0 | 0.8889 / 1109.0 ms / 1.173 (`good_rate` 0.8272) |
| + CircuitBreaker (`results/before/step2_breaker/chaos.json`) | 0.942 / 203.0 ms / 1.232 | 0.0 / không có / 0.174 | 0.8889 / 1125.0 ms / 1.185 (`good_rate` 0.8148) |
| + fallback = bản cuối (`results/chaos.json`) | 1.0 / 172.0 ms / 1.29 | 1.0 / 110.0 ms / 1.203 | 0.8889 / 1109.0 ms / 1.284 (`good_rate` 0.8148) |
 
Đọc bảng: (1) Retry + backoff đưa `errors` từ 0.7681 lên 0.942 và cứu thêm request ở `ratelimit` (0.8519 → 0.8889), nhưng ở `outage` nó nhân đôi tải lên model đã chết (amplification 2.0, 138 lần gọi cho 69 request) mà success vẫn 0.0. (2) Circuit breaker cắt tải vô ích đó: amplification 2.0 → 0.174, tức 12 lần gọi thay vì 138 (giảm hơn 91%), nhưng `outage` vẫn 0.0 vì chưa có đường dự phòng. (3) Thêm fallback sang `fallback-small` đưa `errors` lên 1.0 và `outage` lên 1.0 (`fallback_share` 1.0, p95 TTFT 110.0 ms vì model nhỏ có TTFT nền thấp hơn); giá phải trả là amplification 1.29 và 1.203, vẫn dưới ngưỡng 1.6.
 
**B2.** Status được retry (`RETRYABLE` trong `submission/policy.py`): 429, 500, 502, 503, 504. Lý do: đó là lỗi tạm thời phía provider (quá tải, gateway lỗi, timeout, hết quota ngắn hạn) nên thử lại có xác suất thành công thật: `errors` từ 0.7681 lên 1.0 (`results/before/chaos.json` → `results/chaos.json`). Không retry 400, 401, 403, 404, 422 và các 4xx khác: lỗi nằm ở request hoặc khoá, gửi lại cùng nội dung sẽ lỗi y hệt, chỉ tăng tải và độ trễ. Retry bị giới hạn để không gây bão retry: `max_attempts` = 2 (một lần thử lại mỗi model), backoff mũ có full jitter U(0, min(0.25 s, 0.05 s × 2^(n−1))), nên khuếch đại tải đo được chỉ 1.29 (`errors`), 1.203 (`outage`), 1.284 (`ratelimit`), đều ≤ 1.6. Circuit breaker (mở sau 4 lần lỗi liên tiếp, thử lại một request sau 2 s) cắt các lần gọi vô ích tới model đã chết: ở `outage`, 83 lần gọi provider cho 69 request, tức chỉ thêm 14 lần gọi tới `main-large` trước và giữa các lần dò.
 
**B3.** Ở `ratelimit` (ITPM 15k mỗi key), chờ `retry-after` rồi gửi lại cứu được thêm request: `success_rate` 0.8519 → 0.8889, số 429 cuối cùng 12 → 9 (`results/before/chaos.json` so với `results/chaos.json`; mức này đã đạt ngay ở bước retry, `results/before/step1_retry/chaos.json`). Cái giá là TTFT: `backoff_delay` chờ ít nhất `min(retry-after, RETRY_AFTER_CAP_S = 1.0 s)`, nên request bị 429 thêm gần 1 s vào TTFT và p95 tăng 203.0 → 1109.0 ms, vượt SLO 800 ms; vì vậy `good_rate` (0.8148) thấp hơn `success_rate` (0.8889): 6 request thành công nhưng quá ngưỡng TTFT. Amplification tăng 1.0 → 1.284. Lựa chọn của mình: vẫn tôn trọng `retry-after` nhưng chặn trần 1.0 s và chỉ retry một lần, vì gửi lại sớm hơn provider cho phép chỉ nhận thêm 429 và đốt thêm quota; mình chấp nhận p95 vượt 800 ms ở kịch bản này để người dùng nhận được câu trả lời thay vì lỗi. Thẳng thắn: trần 1.0 s lớn hơn SLO 0.8 s, nên mọi request đã dính 429 đều khó đạt SLO; thành công và độ trễ không cùng tối ưu được khi provider giới hạn tốc độ, và cách chữa bền hơn là giới hạn lưu lượng ở phía tenant (Phần C) thay vì trông vào retry.
 
## Phần C: Công bằng giữa tenant và load shedding
 
**C1.** `tenant_rate_per_s` = 10.0, `tenant_burst` = 15, `max_inflight` = 14 (`submission/policy.py`). Cơ sở: capacity gateway ≈ 15 req/s (6 slot của `main-large`, mỗi request giữ slot ≈ 0.406 s, xem D2). Rate 10 req/s lớn hơn lưu lượng bình thường của một tenant (8 req/s, kịch bản `baseline`) nên tenant bình thường không bị chặn, và nhỏ hơn 30 req/s của `noisy`; ba tenant × 10 = 30 > capacity nên phần vượt còn lại do `should_shed` (`max_inflight`) chặn. Burst 15 = khoảng 1.5 s refill, đủ hấp thụ đợt dồn của lưu lượng Poisson. Kiểm tra bằng số đo (`results/fairness.json`): `noisy` tối đa nhận 10 × 10 s + 15 = 115 request, thực tế nhận 108/305 (191 bị 429, 6 bị 503), còn `shop` (5 req/s, dưới rate) không bị token bucket chặn lần nào.
 
**C2.** Sau khi sửa (`results/fairness.json`): `shop` `good_rate` 0.9444 (34/36 request 200, 2 request 503), p95 TTFT 422.0 ms; `noisy` `good_rate` 0.3541 (108/305 thành công, 191 bị 429, 6 bị 503), p95 TTFT 563.0 ms. Trước khi sửa (`results/before/fairness.json`): `shop` `good_rate` 0.1111 (dù `success_rate` 0.9167: 33 request 200 và 3 request 504), p95 TTFT 9921.0 ms; `noisy` `good_rate` 0.0492 (`success_rate` 0.8689: 265 request 200, 12 request 504, 28 request 429 từ provider), p95 TTFT 9891.0 ms. Tức là trước khi sửa, gần như mọi request đều "thành công" nhưng sau gần 10 giây nên ngoài SLO; sau khi sửa `shop` lên 0.9444 / 422.0 ms, và chính `noisy` cũng tăng `good_rate` gấp khoảng 7 lần, từ 0.0492 lên 0.3541, vì không còn xếp hàng chung. Cơ chế: bản starter không giới hạn và không shed nên mọi request của `noisy` (30 req/s, gấp đôi capacity ≈ 15 req/s) vào hàng đợi chung của 6 slot; hàng đợi dài lên thì TTFT của cả `shop` tăng theo (noisy neighbour). Trả 429/503 ngay thì request thừa mất chưa tới vài ms thay vì xếp hàng rồi vẫn trễ quá 800 ms, nhường slot cho request còn cứu được SLO; người dùng nhận lỗi rõ ràng để thử lại thay vì chờ vô ích.
 
**C3.** Token bucket trong `policy.py` nằm trong bộ nhớ của một process, nên với N replica gateway mỗi replica có bucket riêng và tenant thực tế được nhận tới N × rate. Bản production cần trạng thái dùng chung: lưu bucket theo từng tenant trong Redis và dùng một script Lua để đọc, refill, trừ token trong một bước nguyên tử (tránh race giữa hai replica cùng đọc một số dư); đặt TTL cho key. Giới hạn nên tính theo token chứ không theo request, vì chi phí và quota của provider tính theo token (provider áp ITPM 60 000 mỗi key và 429 khi vượt): một request 10 000 token và một request 50 token không thể tốn bằng nhau. Cần quyết định trước khi Redis lỗi: fail-open (cho qua, mất công bằng) hay fail-closed (chặn, mất availability), thường fail-open kèm giới hạn cục bộ làm lưới an toàn.
 
## Phần D: Capacity, đầu gối, Little's law
 
**D1.** Đầu gối (bậc đầu tiên có `good_rate` < 0.99): 16 req/s ở cả hai bản (`first_step_below_slo_rps` trong `results/before/ramp_meta.json` và `results/ramp_meta.json`). Khác biệt nằm ở phía sau đầu gối. Goodput (req/s) và p95 TTFT (ms) theo tải đưa vào, từ `results/before/ramp.csv` và `results/ramp.csv`:
 
| offered (req/s) | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| starter: goodput | 3.5 | 6.33 | 11.83 | 16.17 | 6.83 | 7.17 | 3.0 |
| starter: p95 TTFT | 157 | 265 | 407 | 828 | 1625 | 3235 | 5203 |
| sau sửa: goodput | 3.5 | 6.33 | 11.83 | 16.5 | 16.33 | 16.67 | 16.83 |
| sau sửa: p95 TTFT | 156 | 187 | 407 | 672 | 703 | 688 | 718 |
 
`max_goodput_rps`: 16.17 (starter) và 16.83 (sau sửa). Bản starter sụp sau đầu gối: goodput ở 28 req/s chỉ còn 3.0, tức 18.6% của đỉnh 16.17, vì hàng đợi tăng làm gần như mọi request quá 800 ms (p95 5203 ms). Bản sửa giữ goodput phẳng 16.3 đến 16.8 và p95 TTFT dưới 800 ms nhờ load shedding: ở 28 req/s goodput 16.83 = 100% đỉnh, vượt ngưỡng 80%.
 
**D2.** Định luật Little: L = λ·W. `main-large` có 6 slot decode (`vlab/provider.py`), nên L tối đa = 6. Thời gian một request giữ slot W ≈ TTFT + 31 × TPOT (32 token đầu ra, `results/baseline.requests.jsonl`) = 0.125 + 31 × 0.00906 ≈ 0.406 s (p50 trong `results/baseline.json`). Suy ra thông lượng bền vững λ = L / W = 6 / 0.406 ≈ 14.8 req/s, khớp mức "capacity ≈ 15 req/s" mà lab nêu và khớp vị trí đầu gối ở 16 req/s (tải 16 > 14.8 nên hàng đợi bắt đầu tích lại). Goodput đo được cao hơn chút (16.5 đến 16.83) vì mỗi bậc chỉ chạy 6 s và TTFT được phép tới 800 ms, nên hàng đợi hấp thụ thêm ≈ 0.675 s: 6 × (6 + 0.675) / 0.406 ≈ 98.6 request trong 6 s ≈ 16.4 req/s, gần số đo. Phép ước lượng này khớp vì trong `ramp` không có lỗi provider nên breaker không mở và `fallback-small` không nhận tải. Cũng theo Little, `max_inflight` = 14 gồm 6 request đang chạy và 8 request xếp hàng, chờ thêm ≈ 8 / 14.8 ≈ 0.54 s, nên TTFT ≈ 0.125 + 0.54 ≈ 0.67 s, khớp p95 TTFT 672 ms ở 16 req/s trong `results/ramp.csv`.
 
**D3.** Số slot cần: L = λ·W = 60 × 0.406 ≈ 24.4 slot. Một replica provider `main-large` có 6 slot (14.8 req/s), nên tối thiểu 24.4 / 6 ≈ 4.07, làm tròn 5 replica ở mức dùng 100%; để có dư địa (dùng ≤ 70%, tránh đầu gối) cần 24.4 / 0.7 ≈ 34.8 slot, tức 6 replica (36 slot). Gateway: một gateway trong lab chạy tới 16.83 req/s goodput, nên 60 / 16.83 ≈ 3.6, làm tròn 4, cộng 1 để chịu mất một node (N+1) thành 5 gateway. Giả định: W không đổi khi tăng tải (32 token đầu ra, TTFT nền không đổi), tải chia đều giữa các replica, slot tăng tuyến tính theo replica, gateway không phải nút cổ chai ở mức đo được, và token bucket phải dùng chung qua Redis khi có nhiều gateway (xem C3).
 
## Phần E: Cảnh báo, runbook, postmortem
 
**E1.** Với SLO 99%, budget 1% của 30 ngày (720 giờ); phần budget tiêu hao khi cháy đều với burn rate B trong cửa sổ dài T là B × T / 720 giờ (cấu hình trong `submission/alerts.json`):
 
| Rule | Cửa sổ dài / ngắn | Burn rate | Tỉ lệ lỗi tương ứng | % budget khi kích hoạt | Mức |
|---|---|---|---|---|---|
| `page-fast` | 60 / 5 phút | 14.4 | 14.4% | 14.4 × 1 / 720 = 2% | page |
| `page-slow` | 360 / 30 phút | 6 | 6% | 6 × 6 / 720 = 5% | page |
| `ticket-chronic` | 4320 / 360 phút | 1 | 1% | 1 × 72 / 720 = 10% | ticket |
 
Cần cả cửa sổ dài và ngắn cùng vượt: cửa sổ dài chống báo nhầm vì một đợt lỗi ngắn, cửa sổ ngắn bảo đảm sự cố vẫn đang diễn ra và cảnh báo tự tắt nhanh khi đã hết. Kết quả `results/alerts.json`: `fast_burn` page sau 34 phút (tỉ lệ lỗi 25% phải kéo trung bình 60 phút lên 14.4%: 14.4 / 25 × 60 ≈ 34.6), `slow_burn` page sau 273 phút (6 / 8 × 360 = 270), `chronic` chỉ mở ticket sau 2200 phút và không page (lỗi 2% < 6%), `blip` (3 phút, 30% lỗi) không kích hoạt gì, `noise_pages` = 0.
 
**E2.** Runbook `page-fast` (burn rate > 14.4 trên cả 60 phút và 5 phút, tức tỉ lệ lỗi > 14.4% và còn đang diễn ra): với tốc độ này budget 30 ngày cạn sau khoảng 2 ngày, nên xử lý ngay.
 
1. **Nhận page (≤ 5 phút).** Ack cảnh báo, ghi giờ bắt đầu, mở kênh sự cố, đặt một người chỉ huy.
2. **Xác định phạm vi (≤ 10 phút).** Trong `results/*.requests.jsonl` (log JSON mỗi request), lọc theo các field `status` và `reason` (429, 503, 504), nhóm theo `tenant` và `model`, xem `fallback` (có đang dùng model dự phòng không) và `attempts` (có đang retry nhiều không), rồi lần theo một request cụ thể bằng `correlation_id`. Trong span (`*.spans.jsonl`), đối chiếu `gen_ai.request.model` với `gen_ai.response.model` (khác nhau nghĩa là đã fallback) và `http.response.status_code`. Câu hỏi: lỗi do provider (503 hàng loạt), do một tenant (429 dồn), hay do chính gateway (quá tải, nghẽn slot)?
3. **Giảm thiệt hại trước, tìm nguyên nhân sau.** Nếu `main-large` lỗi: xác nhận circuit breaker đã mở và request đang chuyển sang `fallback-small`, nếu chưa thì bật tay fallback. Nếu một tenant gây quá tải: siết `tenant_rate_per_s` của tenant đó. Nếu hàng đợi dài: hạ `max_inflight` để shed sớm (503 ngay tốt hơn xếp hàng). Nếu vừa triển khai thay đổi: rollback.
4. **Thông báo.** Cập nhật trạng thái cho đội và người dùng bị ảnh hưởng mỗi 30 phút. Leo thang lên người trực thứ hai nếu sau 30 phút lỗi vẫn > 14.4%.
5. **Kết thúc khi:** burn rate xuống dưới 14.4 ở cả cửa sổ 60 và 5 phút và giữ ổn định; kiểm tra `page-slow` không kích hoạt tiếp.
6. **Sau sự cố.** Ghi lượng budget đã dùng, mở postmortem trong 2 ngày làm việc, tạo action item có chủ và hạn.
 
**E3.** Postmortem `fast_burn` (kịch bản mô phỏng `burn`, số liệu từ `results/alerts.json`; không quy lỗi cho cá nhân nào).
 
- **Tóm tắt.** Trong 60 phút, 25% request lỗi. Sự cố tiêu hao 4.66% budget tháng (`budget_consumed` 0.0466). Rule `page-fast` page sau 34 phút kể từ lúc bắt đầu (phút 7800 của dòng thời gian mô phỏng).
- **Tác động.** Khoảng 1 trên 4 request thất bại trong 1 giờ; SLO 99% bị vượt tốc độ cho phép (burn rate thực tế 25 / 1 = 25, cao hơn ngưỡng 14.4).
- **Dòng thời gian.** Phút 0: lỗi bắt đầu, 25% request thất bại. Phút 34: trung bình 60 phút vượt 14.4% và cửa sổ 5 phút cùng vượt, page được gửi. Phút 60: sự cố kết thúc.
- **Nguyên nhân.** Kịch bản mô phỏng không nêu nguyên nhân gốc; giả định là provider trả lỗi 5xx cho một phần lớn request. Điều hệ thống cho thấy rõ là vì sao phát hiện sau 34 phút: rule dùng trung bình 60 phút nên cần 14.4 / 25 × 60 ≈ 34.6 phút lỗi liên tục mới vượt ngưỡng.
- **Điều làm tốt.** Page đúng loại; `blip` 3 phút không bị page nên không có báo động giả (`noise_pages` = 0).
- **Điều chưa tốt.** Trong 34 phút chờ page, khoảng 2% budget đã mất (25% × 34 phút ≈ 8.5 phút trong 432 phút) khi chưa ai biết.
- **Việc cần làm.** (1) Thử thêm rule page cho cửa sổ 15 phút / 1 phút ở burn rate cao hơn để rút thời gian phát hiện, đo lại `noise_pages` phải vẫn bằng 0. Owner: SRE phụ trách cảnh báo (người viết `alerts.json`), hạn 1 tuần. (2) Bảo đảm retry, breaker và fallback (Phần B) bật sẵn để giảm tỉ lệ lỗi người dùng thấy. Owner: chủ dịch vụ gateway (người giữ `policy.py`), hạn 1 tuần. (3) Diễn tập runbook E2 mỗi quý và đo thời gian từ page đến giảm thiệt hại. Owner: trưởng nhóm trực (on-call lead), hạn quý này.
 
## Ghi chú dùng AI

Dùng gemini 4 Neon hệ thống lại kết quả chạy code để viết báo cáo.