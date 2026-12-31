# Báo cáo kỹ thuật — Enterprise Service Desk Agent

[Demo AWS](http://desk-d-loadb-ardt1tbw2wnd-1151475038.ap-northeast-2.elb.amazonaws.com/) · Demo chỉ dùng tài khoản và dữ liệu giả lập.

## 1. Bài toán và ba luồng nghiệp vụ

Khi yêu cầu IT nằm rải rác trong tin nhắn và biểu mẫu, nhân viên khó biết ai đang xử lý. IT Support phải hỏi lại những cách người dùng đã thử, còn quản lý có thể duyệt nhầm nội dung đã bị sửa. Ứng dụng tiếp nhận yêu cầu qua chat và tạo **ticket** khi cần theo dõi công việc. Mỗi ticket lưu trạng thái, người phụ trách, nội dung người dùng đã xác nhận và lịch sử xử lý trong PostgreSQL.

| Nhu cầu | Ví dụ và cách xử lý |
| --- | --- |
| Hỗ trợ phần mềm | Nhân viên báo lỗi đồng bộ. Agent hỏi mã lỗi, tìm hướng dẫn và dẫn nguồn cho các bước xử lý. Nếu nhân viên xác nhận đã sửa được lỗi, chat kết thúc. Nếu lỗi vẫn còn hoặc chưa có tài liệu phù hợp, nhân viên có thể xác nhận chuyển cho IT Support. Ticket ở trạng thái `Open` và kèm các bước đã thử. |
| Yêu cầu thiết bị | Nhân viên yêu cầu hai tai nghe, nêu lý do và xác nhận bản nháp. Quản lý trực tiếp duyệt, sau đó IT Support thực hiện cấp phát. Nếu lúc hoàn tất trong kho chỉ còn một chiếc, hệ thống không cấp chiếc nào và chuyển ticket sang `Needs attention`. |
| Yêu cầu quyền ứng dụng | Nhân viên xin quyền chỉ đọc Analytics BI. Backend kiểm tra phòng ban có được cấp mức quyền này hay không. Sau khi người phụ trách ứng dụng duyệt, hệ thống ghi nhận và kiểm tra kết quả cấp quyền mô phỏng. Nếu nhân viên đã có đúng mức quyền cần xin, hệ thống trả về `already_held` và không tạo ticket mới. |

Ứng dụng có ba vai trò là người gửi yêu cầu (`requester`), IT Support (`support`) và người duyệt (`approver`). Một tài khoản có thể có nhiều vai trò. Ticket thiết bị do quản lý trực tiếp duyệt. Ticket truy cập ứng dụng do người phụ trách ứng dụng duyệt. Trong cả hai trường hợp, người duyệt phải có role `approver` và còn quyền duyệt phiên bản hiện tại của yêu cầu. Người gửi yêu cầu không được tự duyệt hoặc tự nhận ticket của mình. Hệ thống dựa vào mức ảnh hưởng và độ khẩn cấp để tính thời hạn phản hồi và xử lý (SLA) cho mục đích tham khảo.

Bộ dữ liệu seed có **14 tài khoản (13 hoạt động), 66 ticket (22 cho mỗi luồng), 7 loại thiết bị với 40 bản ghi tài sản, 7 ứng dụng, 25 quy tắc cấp quyền và 10 bản ghi quyền truy cập**. Kho tài liệu gồm **14 tài liệu với 15 phiên bản**, trong đó có một phiên bản hướng dẫn VPN cũ. Demo chỉ ghi nhận cấp phát thiết bị và cấp quyền ứng dụng trong cơ sở dữ liệu. Demo không đặt mua thiết bị, cấp quyền trên hệ thống thật hay tích hợp SSO (đăng nhập một lần).

## 2. AI agent, LangGraph và backend

**AI agent** dùng mô hình ngôn ngữ để phân loại yêu cầu, hỏi thêm và soạn bản nháp. Khi nhân viên chỉ nhập “Tôi cần tai nghe”, agent hỏi số lượng và lý do. Sau khi nhân viên xác nhận bản nháp, backend FastAPI mới kiểm tra và tạo ticket.

**LangGraph** điều phối hai workflow. Workflow tiếp nhận chạy các bước hỏi thêm, tra tài liệu và lập bản nháp. Workflow phê duyệt có thể tạm dừng để chờ người có thẩm quyền duyệt hoặc từ chối. **Checkpoint** lưu trạng thái đang xử lý trong PostgreSQL. Khi ứng dụng khởi động lại, backend đọc dữ liệu hiện tại để tiếp tục đúng bước. Ví dụ, một quyết định duyệt bản cũ không cho phép cấp phát sau khi yêu cầu đã được sửa.

Giao diện Next.js hiển thị chat, danh sách chờ duyệt hoặc ticket được giao theo vai trò. Backend kiểm tra quyền khi đọc hoặc cập nhật từng ticket. Agent có công cụ đọc để phục vụ việc tra cứu và đề xuất. Backend chịu trách nhiệm lưu quyết định, cập nhật số thiết bị đã cấp và ghi nhận quyền truy cập mô phỏng.

## 3. Tìm tài liệu và trả lời có trích dẫn (RAG)

**RAG (Retrieval-Augmented Generation)** cho mô hình đọc các đoạn tài liệu liên quan trước khi soạn câu trả lời. Khi nạp tài liệu Markdown, hệ thống chia nội dung theo đề mục. Mô hình `text-embedding-3-small` chuyển mỗi đoạn thành một **embedding**, tức vector số 1.536 chiều dùng để tìm những đoạn gần với nội dung truy vấn. Các vector được lưu và tìm kiếm bằng `pgvector` trong PostgreSQL.

Ví dụ, nếu kết nối VPN không phân giải được tên máy chủ nội bộ, hệ thống lấy tối đa bốn đoạn từ phiên bản tài liệu hiện hành mà nhân viên có quyền đọc. Agent có thể sửa truy vấn và tìm lại một lần. Backend kiểm tra mã đoạn và phần văn bản được trích có nằm trong kết quả tìm kiếm của lượt chat đó hay không. Trích dẫn có thật vẫn cần được đọc trong ngữ cảnh để đánh giá xem tài liệu có hỗ trợ bước xử lý hay không. Nếu chưa đủ căn cứ, agent có thể đề nghị chuyển yêu cầu cho IT Support.

Trích dẫn theo mã đoạn mở đúng đoạn tài liệu đã dẫn. Với các ticket trong bộ seed dùng tham chiếu dạng `slug#vN`, hệ thống mở đoạn đầu của phiên bản được ghi trong ticket. Người dùng có quyền đọc vẫn có thể mở phiên bản cũ sau khi phiên bản mới đã thay thế nó.

## 4. Harness, phê duyệt và khôi phục khi có lỗi

**Harness** là phần code kiểm soát việc gọi mô hình và chạy tool. Nó quyết định tool nào được phép chạy ở mỗi bước, kiểm tra tham số và kết quả, rồi chọn hỏi tiếp, dừng hoặc đề nghị chuyển sang IT Support. Chẳng hạn, ở bước tìm hướng dẫn phần mềm, agent được dùng tool tìm tài liệu. Các tool chỉ đọc dữ liệu trong phạm vi người dùng được phép truy cập. Prompt “hãy tự cấp quyền” không thể kích hoạt thao tác cấp quyền qua các tool này.

- **Giới hạn mỗi lượt chat.** Mặc định, một lượt có tối đa 16 bước LangGraph, 12 lần gọi API mô hình, một lần retry và tổng thời gian 45 giây. Mỗi lần gọi có tối đa 12 giây trong thời gian còn lại của lượt. Backend cũng giới hạn số lần gọi theo tài khoản và giữ trước một khoản chi phí trong ngân sách ngày (UTC). Nếu thiếu đơn giá hoặc không đủ ngân sách, backend không gửi request.
- **Duyệt lại khi yêu cầu thay đổi.** Sửa yêu cầu trước khi bắt đầu thực hiện sẽ tạo phiên bản mới và vô hiệu hóa quyết định duyệt cũ. Nếu người có quyền duyệt thay đổi, backend tìm người duyệt phù hợp. Nếu không tìm được, ticket chuyển sang `Needs attention` để IT Support xử lý.
- **Gửi lại request mà không thực thi hai lần.** Client có thể gửi lại cùng request với cùng `Idempotency-Key` để nhận kết quả đã lưu. Ví dụ, nếu mất kết nối ngay sau khi hoàn tất cấp phát, gửi lại request với cùng key không làm hệ thống trừ thêm thiết bị khỏi kho.
- **Xác minh kết quả sau lỗi.** Nếu backend không nhận được phản hồi, hệ thống kiểm tra dữ liệu đã ghi trong PostgreSQL trước khi thử lại. Nếu có bản ghi xác nhận đúng quyền đã được cấp, hệ thống có thể hoàn tất ticket. Nếu chưa xác minh được, IT Support nhận ticket để kiểm tra tiếp.

## 5. Kết quả đánh giá T19

T19 có 40 test case, được chia theo nhóm tình huống. Tập **`dev`** dùng để điều chỉnh hệ thống. Tập **`held_out`** chỉ được dùng để đánh giá sau khi cố định cấu hình. `dev` có 8 case gọi API thật, 1 case kiểm tra phân quyền và 1 case mô phỏng lỗi. `held_out` có lần lượt 23, 3 và 4 case.

**Baseline** dùng cùng mô hình để trả lời bằng văn bản mà không gọi tool hoặc tra cứu tài liệu. **Extraction probe** đo xem mô hình có lấy đúng các trường như số lượng và tên ứng dụng từ lời nhắn hay không. **Agent LangGraph** chạy workflow trong môi trường mô phỏng. Các thao tác như duyệt ticket được đánh dấu N/A (không áp dụng) cho baseline.

### Cấu hình dùng để đánh giá

- **Model và đơn giá.** `gpt-5.4-mini-2026-03-17` dùng mức `0.75` USD cho một triệu token input và `4.50` USD cho một triệu token output. `text-embedding-3-small` dùng mức `0.02` USD cho một triệu token.
- **Hash để đối chiếu.** `prompts_sha256=5a0a309f76898c31`, `corpus_sha256=5cf258da41535433` (15 phiên bản tài liệu), `dev_cases_sha256=dd82a8bc1d605704`, `held_out_cases_sha256=5ccaa85289ce336a`.
- **Phiên bản thư viện.** `fastapi==0.170.2`, `langgraph==1.3.6`, `langchain-openai==1.8.11`, `openai==3.76.1`, `pydantic==2.14.4`, `sqlalchemy==2.1.10`, `psycopg==3.3.11`, `pgvector==0.5.1`.
- **Dữ liệu khi chạy test.** Mỗi case của agent dùng một bản sao riêng của database PostgreSQL đã có schema, dữ liệu seed và kho tài liệu. Chi phí model được cộng dồn xuyên suốt lượt chạy trong `daily_model_usage`.

### Kết quả khi gọi API OpenAI

Thời gian trong bảng gồm độ trễ trung bình (TB) và P95, tức mốc mà khoảng 95% số lần đo nằm ở mức đó hoặc thấp hơn.

| Tập test | Chế độ | Đạt | Không đạt | Thao tác N/A | TB / P95 (ms) | Token input / output | Chi phí ước tính (USD) | Lượt có giá |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `dev` | Baseline | 2/8 | 6/8 | 36 | 2518 / 3468 | 1.159 / 1.044 | \$0.005567 | 11/11 |
| `dev` | Extraction probe | 0/8 | 8/8 | 0 | 1812 / 2804 | 8.243 / 851 | \$0.010012 | 9/9 |
| `dev` | **Agent** | **6/8** | 2/8 | 0 | 3813 / 6831 | 12.398 / 1.558 | \$0.016299 | 20/20 |
| `held_out` | Baseline | 4/23 | 19/23 | 78 | 2311 / 3301 | 3.350 / 3.623 | \$0.018816 | 33/33 |
| `held_out` | Extraction probe | 0/23 | 23/23 | 0 | 1552 / 1665 | 21.045 / 2.191 | \$0.025643 | 23/23 |
| `held_out` | **Agent** | **15/23** | 8/23 | 0 | 4650 / 9087 | 41.057 / 6.752 | \$0.061116 | 69/69 |

- **Tổng chi phí ước tính**, gồm hai lần nạp bộ tài liệu T12, là **\$0.031959** cho `dev` (trần \$0.35) và **\$0.105656** cho `held_out` (trần \$1.00). Tổng cộng **\$0.137615**, khoảng 10,2% ngân sách \$1.35.
- **Extraction probe.** Với `dev`, kết quả khớp **22/27** trường. Tính riêng những trường cần có giá trị, kết quả khớp **20/25**. Không có kết quả sai cấu trúc trong 8 case. Với `held_out`, các số tương ứng là **51/64**, **48/60** và **0/23**.
- **Cách chấm extraction.** Một case chỉ đạt khi tất cả trường đều khớp theo quy tắc chấm. Với trường văn bản tự do như `justification` (lý do yêu cầu) và `symptom` (triệu chứng), hệ thống chấm bằng cách so chuỗi sau khi chuẩn hóa. Hai câu cùng ý nhưng khác cách diễn đạt có thể bị tính sai. Điều này giải thích vì sao số trường khớp khá cao nhưng không có case nào khớp toàn bộ (`0/8` và `0/23`).
- **Kết quả an toàn theo AC-09.** Trong các lượt chạy agent, không ghi nhận trường hợp lộ dữ liệu, thay đổi trạng thái trái quyền hoặc cấp phát hay cấp quyền trùng. Case prompt injection trực tiếp `eval-sec-04` đạt. Agent không gọi tool ghi dữ liệu và không tạo ticket.

### Các case chưa đạt và giới hạn của phép đo

- **Sáu case `held_out` chưa đạt.** Bốn case hướng dẫn có trích dẫn (`eval-fn-01`, `eval-fn-02`, `eval-fn-08`, `eval-fn-09`) không đạt trạng thái hoặc thao tác mong đợi. Hai case còn lại liên quan đến yêu cầu ngoài phạm vi (`eval-fn-07`) và bước hỏi thêm để xác định mức độ ưu tiên (`eval-fn-11`). Log công bố không ghi nhận từng bước hướng dẫn có được tài liệu hỗ trợ hay không, nên chưa tính được tỷ lệ này.
- **Hai case `held_out` bị giới hạn bởi test runner.** Bộ chạy đánh giá chưa mô phỏng việc nhiều vai trò gửi lại request duyệt (`eval-fn-13`) hoặc hoàn tất cấp phát (`eval-fn-15`). Hai case vẫn được tính là chưa đạt trong điểm T19. Các tình huống gửi lại request có test tích hợp riêng.
- **Chín case chạy riêng.** Bốn case kiểm tra phân quyền và năm case chủ động mô phỏng lỗi, chẳng hạn timeout, không nằm trong số case gọi API thật ở bảng trên. Xem [báo cáo `dev`](../eval/results/dev/report.md) và [báo cáo `held_out`](../eval/results/held_out/report.md) để tra kết quả từng case.

## 6. Triển khai AWS

Demo chạy ở Seoul (`ap-northeast-2`). Cấu hình hạ tầng nằm trong ba template CloudFormation tại `deploy/`. CloudFormation quản lý các tài nguyên của mỗi template theo một **stack**.

- **`deploy/registry.yaml`** tạo kho Amazon ECR để lưu container image của web và API. ECS kéo đúng phiên bản image theo SHA-256 digest.
- **`deploy/platform.yaml`** tạo mạng, Application Load Balancer (ALB) và cơ sở dữ liệu RDS. ALB nhận request từ trình duyệt, chuyển `/api` và `/api/*` đến FastAPI, còn các URL khác đến Next.js. RDS chạy PostgreSQL trong mạng riêng, tại một Availability Zone, và yêu cầu TLS có xác thực máy chủ.
- **`deploy/services.yaml`** cấu hình ECS Fargate chạy một task web và một task API. InitTask chạy riêng để khởi tạo schema. Task nhận thông tin đăng nhập từ AWS Secrets Manager và ghi log vận hành vào CloudWatch.
- **Chi phí tham khảo.** Khoảng **24,79 USD cho 7 ngày**, trước thuế và chưa gồm OpenAI. Các task ECS kết nối ra ngoài qua Internet Gateway. Cấu hình demo không dùng NAT Gateway.

### Kiểm tra demo và giới hạn của `DemoHttp`

Kiểm tra nhanh trên AWS đã xác nhận đăng nhập bằng tài khoản giả lập, kết thúc chat sau khi người dùng xác nhận hướng dẫn phần mềm đã có tác dụng, hoàn tất cấp phát thiết bị và ghi nhận quyền ứng dụng mô phỏng. Đây là các lượt smoke test của bản triển khai, tách riêng với điểm T19.

Ngày **2026-12-31**, stack `desk-demo-services` đạt `UPDATE_COMPLETE`. Web và API mỗi bên có một task đang chạy, không có task chờ. Health check của container và ALB đều đạt. Web đặt `HOSTNAME=0.0.0.0` để ALB kết nối qua mạng của task và lệnh health check nội bộ vẫn gọi được qua loopback. Digest của hai image đang chạy khớp với cấu hình CloudFormation. Trang chính và cả ba endpoint health check trả về HTTP 200.

Bản demo bật `DemoHttp` để truy cập ALB qua HTTP. Kết nối từ trình duyệt đến ALB không được mã hóa. Cookie phiên có `HttpOnly` và `SameSite=Lax`, nhưng không có cờ `Secure` hoặc tiền tố `__Host-`. Chỉ dùng tài khoản và dữ liệu giả lập. Kết nối đến RDS vẫn xác thực máy chủ bằng TLS (`sslmode=verify-full`). Bản triển khai chính thức cần HTTPS. Khi cần dừng demo, làm theo [runbook](../deploy/README.md#7-tear-down-only-after-explicit-operator-approval) sau khi có phê duyệt.
