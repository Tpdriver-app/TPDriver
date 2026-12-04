"""Kiểm thử engine TP Driver với server Drive giả lập.  Chạy:  python tests/test_engine.py"""
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="dftest_")
os.environ["TPDRIVER_HOME"] = os.path.join(TMP, "home")

from fake_drive import FOLDER, FakeDrive  # noqa: E402

from tpdriver.auth import StaticCredentials  # noqa: E402
from tpdriver.config import Settings  # noqa: E402
from tpdriver.drive import DriveClient, parse_drive_link  # noqa: E402
from tpdriver.transfers import CANCELLED, DONE, PAUSED, RUNNING, TransferManager  # noqa: E402

rnd = os.urandom


def build_tree(fd: FakeDrive):
    fd.add("F1", "Ảnh cưới", FOLDER, "root")
    fd.add("a1", "IMG_0001.jpg", "image/jpeg", "F1", rnd(300_000))
    fd.add("a2", "IMG_0001.jpg", "image/jpeg", "F1", rnd(200_000))       # trùng tên
    fd.add("a3", "img_0001.JPG", "image/jpeg", "F1", rnd(100_000))       # trùng không phân biệt hoa thường
    fd.add("big", "video:clip?.mp4", "video/mp4", "F1", rnd(6_500_000))  # ký tự cấm + file lớn chia đoạn
    fd.add("F2", "Album", FOLDER, "F1")
    fd.add("b1", "x.png", "image/png", "F2", rnd(50_000))
    fd.add("F3", "Album", FOLDER, "F1")                                   # thư mục trùng tên
    fd.add("b2", "y.png", "image/png", "F3", rnd(10))
    fd.add("E", "Rỗng", FOLDER, "F1")                                     # thư mục rỗng
    fd.add("z0", "empty.txt", "text/plain", "F1", b"")                    # file 0 byte
    fd.add("doc", "Hợp đồng", "application/vnd.google-apps.document", "F1")
    fd.add("sc", "Lối tắt", "application/vnd.google-apps.shortcut", "F1",
           extra={"shortcutDetails": {"targetId": "b1", "targetMimeType": "image/png"}})
    fd.add("loop", "Vòng", "application/vnd.google-apps.shortcut", "F2",
           extra={"shortcutDetails": {"targetId": "F1", "targetMimeType": FOLDER}})


EXPECT = {
    "Ảnh cưới/IMG_0001.jpg": "a1",
    "Ảnh cưới/IMG_0001 (1).jpg": "a2",
    "Ảnh cưới/img_0001 (2).JPG": "a3",
    "Ảnh cưới/video_clip_.mp4": "big",
    "Ảnh cưới/Album/x.png": "b1",
    "Ảnh cưới/Album (1)/y.png": "b2",
    "Ảnh cưới/empty.txt": "z0",
    "Ảnh cưới/Lối tắt": "b1",
}


def make_manager(fd, **settings):
    api, up = fd.start() if not hasattr(fd, "server") else fd.urls
    fd.urls = (api, up)
    s = Settings(Path(TMP) / f"settings_{time.time()}.json")
    s.update({"bandwidth_mode": "unlimited", "segment_min_size_mb": 1, "segments_per_file": 4,
              "parallel_files": 3, **settings})
    client = DriveClient(StaticCredentials(), api, up, max_retries=3)
    return TransferManager(client, s), client


def wait_state(job, states, timeout=60):
    t = time.time()
    while time.time() - t < timeout:
        if job.state in states and not (job.thread and job.thread.is_alive()):
            return
        time.sleep(0.1)
    raise AssertionError(f"timeout, state={job.state} msg={job.message} errors={job.errors[-3:]}")


def check_tree(fd, dest):
    for rel, fid in EXPECT.items():
        p = Path(dest) / rel
        assert p.exists(), f"thiếu {rel}"
        assert hashlib.md5(p.read_bytes()).hexdigest() == hashlib.md5(fd.data[fid]).hexdigest(), f"sai nội dung {rel}"
    assert (Path(dest) / "Ảnh cưới/Rỗng").is_dir(), "mất thư mục rỗng"
    assert (Path(dest) / "Ảnh cưới/Hợp đồng.docx").read_bytes().startswith(b"EXPORT doc")
    left = [p for p in Path(dest).rglob("*.tpdpart*")]
    assert not left, f"còn file tạm {left}"


def test_full_download():
    fd = FakeDrive()
    build_tree(fd)
    mgr, _ = make_manager(fd)
    dest = os.path.join(TMP, "dl1")
    job = mgr.add_download("F1", dest_dir=dest)
    wait_state(job, {DONE})
    assert job.files_failed == 0, job.errors
    check_tree(fd, dest)
    assert fd.range_requests >= 4, "file lớn phải được chia đoạn"
    print("✔ tải đủ cây thư mục, đánh số trùng tên, thư mục rỗng, export Google Docs, lối tắt")
    # tải lại vào cùng chỗ → bỏ qua file đã có
    before = fd.range_requests
    job2 = mgr.add_download("F1", dest_dir=dest)
    wait_state(job2, {DONE})
    assert fd.range_requests == before, "không được tải lại file đã có"
    print("✔ tải lại cùng thư mục: chỉ kiểm tra, không tải lại file đã đủ")
    mgr.shutdown()


def test_flaky_network():
    fd = FakeDrive()
    build_tree(fd)
    fd.flaky = 0.08
    mgr, _ = make_manager(fd)
    dest = os.path.join(TMP, "dl2")
    job = mgr.add_download("F1", dest_dir=dest)
    wait_state(job, {DONE}, timeout=240)
    assert job.files_failed == 0, job.errors
    check_tree(fd, dest)
    print(f"✔ mạng chập chờn (cắt kết nối ngẫu nhiên): vẫn tải đủ, {fd.range_requests} lần nối lại")
    mgr.shutdown()


def test_pause_resume_and_md5():
    fd = FakeDrive()
    build_tree(fd)
    fd.slow = 0.01
    fd.corrupt_once.add("a1")
    mgr, _ = make_manager(fd)
    dest = os.path.join(TMP, "dl3")
    job = mgr.add_download("F1", dest_dir=dest)
    t = time.time()
    while job.done_bytes < 2_000_000 and time.time() - t < 30:
        time.sleep(0.05)
    t0 = time.time()
    mgr.pause(job)
    wait_state(job, {PAUSED})
    print(f"  dừng sau {time.time() - t0:.2f}s, đã có {job.done_bytes} byte")
    parts = list(Path(dest).rglob("*.tpdpart"))
    assert parts, "phải giữ file .tpdpart để tải nối"
    done_at_pause = job.done_bytes
    # Tiếp tục 1 lúc rồi giả lập TẮT APP giữa chừng → mở lại phải tự tải nối
    mgr.resume(job)
    t = time.time()
    while job.done_bytes < done_at_pause + 1_000_000 and time.time() - t < 30:
        time.sleep(0.05)
    assert job.done_bytes >= done_at_pause, "resume không được tải lại từ đầu"
    mgr.shutdown()
    fd.slow = 0
    mgr2, _ = make_manager(fd)
    job2 = mgr2.get(job.id)
    assert job2 is not None
    wait_state(job2, {DONE})
    assert job2.files_failed == 0, job2.errors
    check_tree(fd, dest)
    assert "a1" not in fd.corrupt_once, "file hỏng phải được phát hiện"
    print("✔ tạm dừng/tiếp tục, tắt app giữa chừng → mở lại tự tải nối; file sai MD5 tự tải lại")
    mgr2.shutdown()


def test_cancel():
    fd = FakeDrive()
    build_tree(fd)
    fd.slow = 0.02
    mgr, _ = make_manager(fd)
    dest = os.path.join(TMP, "dl4")
    job = mgr.add_download("F1", dest_dir=dest)
    t = time.time()
    while job.state != RUNNING or job.done_bytes < 500_000:
        time.sleep(0.05)
        assert time.time() - t < 30
    t0 = time.time()
    mgr.cancel(job)
    wait_state(job, {CANCELLED})
    took = time.time() - t0
    assert took < 2, f"huỷ chậm {took}"
    assert not list(Path(dest).rglob("*.tpdpart*")), "huỷ phải dọn file tạm"
    print(f"✔ huỷ tức thì ({took:.2f}s) và dọn sạch file tạm")
    mgr.shutdown()


def test_bandwidth_limit():
    fd = FakeDrive()
    fd.add("F", "L", FOLDER, "root")
    fd.add("f", "f.bin", "x", "F", rnd(3_000_000))
    mgr, _ = make_manager(fd, bandwidth_mode="limit", bandwidth_limit_mbps=1.0)
    job = mgr.add_download("F", dest_dir=os.path.join(TMP, "dl5"))
    t0 = time.time()
    wait_state(job, {DONE})
    took = time.time() - t0
    assert 2.0 < took < 5, took
    print(f"✔ giới hạn 1 MB/s: 3 MB mất {took:.1f}s")
    mgr.shutdown()


def test_upload():
    fd = FakeDrive()
    fd.add("UP", "Đích", FOLDER, "root")
    mgr, client = make_manager(fd)
    src = Path(TMP) / "src" / "Tiệc cưới"
    (src / "Sub" / "Rỗng").mkdir(parents=True)
    files = {"a.jpg": rnd(20_000_000), "Sub/b.mov": rnd(9_000_000), "Sub/c.txt": b"", "Sub/.DS_Store": b"x"}
    for rel, b in files.items():
        (src / rel).write_bytes(b)
    job = mgr.add_upload([str(src)], "UP", "Đích")
    wait_state(job, {DONE})
    assert job.files_failed == 0, job.errors
    by_name = {f["name"]: f for f in fd.files.values()}
    assert by_name["Tiệc cưới"]["mimeType"] == FOLDER and by_name["Rỗng"]["mimeType"] == FOLDER
    for rel, b in files.items():
        name = rel.split("/")[-1]
        if name == ".DS_Store":
            assert name not in by_name
            continue
        assert fd.data[by_name[name]["id"]] == b, name
    tops = job.top_level_ids()
    assert tops == [(by_name["Tiệc cưới"]["id"], "Tiệc cưới")], tops
    n_files = len(fd.files)
    job2 = mgr.add_upload([str(src)], "UP", "Đích")
    wait_state(job2, {DONE})
    assert len(fd.files) == n_files, "tải lên lần 2 không được tạo bản trùng"
    link = client.share_link(by_name["a.jpg"]["id"])
    assert fd.files[by_name["a.jpg"]["id"]].get("shared")
    print("✔ tải lên thư mục (resumable 32MB/khúc), bỏ rác hệ thống, không nhân đôi khi tải lại, lấy link share", link)
    mgr.shutdown()


def test_parse_link():
    cases = {
        "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp?usp=sharing": "1AbCdEfGhIjKlMnOp",
        "https://drive.google.com/file/d/1ZZZZZZZZZZZ/view?usp=drive_link": "1ZZZZZZZZZZZ",
        "https://drive.google.com/open?id=1YYYYYYYYYYYY": "1YYYYYYYYYYYY",
        "https://drive.google.com/drive/u/1/folders/0B_abcdefghijk?resourcekey=0-xyz": "0B_abcdefghijk",
    }
    for link, fid in cases.items():
        assert parse_drive_link(link)[0] == fid, link
    assert parse_drive_link(list(cases)[3])[1] == "0-xyz"
    print("✔ nhận diện link Google Drive")


def test_scan_link():
    from tpdriver.drive import find_drive_links, scan_summary
    fd = FakeDrive()
    build_tree(fd)
    api, up = fd.start()
    client = DriveClient(StaticCredentials(), api, up, max_retries=2)
    r = scan_summary(client, "F1")
    real_bytes = sum(len(fd.data[k]) for k in ("a1", "a2", "a3", "big", "b1", "b2", "z0"))
    assert r["is_folder"] and r["name"] == "Ảnh cưới", r
    assert r["files"] == 9 and r["bytes"] == real_bytes, r   # 7 file + 1 Google Doc + 1 lối tắt file
    one = scan_summary(client, "big")
    assert not one["is_folder"] and one["bytes"] == 6_500_000
    msg = ("Anh ơi ảnh đây nhé https://drive.google.com/drive/folders/1AbCdEfGhIjK?usp=sharing "
           "với video https://drive.google.com/file/d/1ZzZzZzZzZzZ/view, cảm ơn!")
    assert len(find_drive_links(msg)) == 2
    print("✔ kiểm tra link trước khi tải: đếm đúng số file & dung lượng; lọc link từ đoạn tin nhắn")


def test_upload_partial_chunks():
    fd = FakeDrive()
    fd.add("UP", "Đích", FOLDER, "root")
    fd.partial_puts = 3
    mgr, _ = make_manager(fd)
    src = Path(TMP) / "src2"
    src.mkdir()
    data = rnd(70_000_000)
    (src / "phim.mp4").write_bytes(data)
    job = mgr.add_upload([str(src / "phim.mp4")], "UP", "Đích")
    wait_state(job, {DONE}, timeout=120)
    assert job.files_failed == 0, job.errors
    up = [f for f in fd.files.values() if f["name"] == "phim.mp4"][0]
    assert fd.data[up["id"]] == data
    print("✔ tải lên khi Google chỉ nhận 1 phần khúc: tự nối đúng chỗ, MD5 khớp")
    mgr.shutdown()


def test_upload_pause_instant():
    fd = FakeDrive()
    fd.add("UP", "Đích", FOLDER, "root")
    fd.conn_bps = 2_000_000          # mạng tải lên chậm 2 MB/s
    mgr, _ = make_manager(fd)
    src = Path(TMP) / "src3"
    src.mkdir()
    (src / "video.mp4").write_bytes(rnd(80_000_000))
    job = mgr.add_upload([str(src / "video.mp4")], "UP", "Đích")
    t = time.time()
    while job.done_bytes < 3_000_000:
        time.sleep(0.05)
        assert time.time() - t < 30, job.errors
    t0 = time.time()
    mgr.pause(job)
    wait_state(job, {PAUSED})
    took = time.time() - t0
    assert took < 1.5, f"tạm dừng tải lên chậm {took:.1f}s"
    print(f"✔ tạm dừng khi đang tải lên mạng chậm: dừng sau {took:.2f}s (không phải chờ hết khúc 32 MB)")
    mgr.shutdown()


def test_multi_account():
    fd = FakeDrive()
    build_tree(fd)
    api, up = fd.start()
    made = []

    def factory(acc):
        made.append(acc)
        return DriveClient(StaticCredentials(acc), api, up)
    s = Settings(Path(TMP) / "s_multi.json")
    s.update({"bandwidth_mode": "unlimited"})
    done = []
    mgr = TransferManager(DriveClient(StaticCredentials("a"), api, up), s, client_factory=factory,
                          current_account="a@gmail.com", on_job_done=lambda j: done.append(j.id))
    mgr.set_account("b@gmail.com", factory("b@gmail.com"))
    job = mgr.add_download("b1", dest_dir=os.path.join(TMP, "dlm"))
    assert job.account == "b@gmail.com"
    wait_state(job, {DONE})
    time.sleep(0.3)
    assert done == [job.id], done
    print("✔ nhiều tài khoản: job nhớ đúng tài khoản; báo xong để hiện thông báo")
    mgr.shutdown()


if __name__ == "__main__":
    test_multi_account()
    test_upload_pause_instant()
    test_upload_partial_chunks()
    test_scan_link()
    test_parse_link()
    test_full_download()
    test_flaky_network()
    test_pause_resume_and_md5()
    test_cancel()
    test_bandwidth_limit()
    test_upload()
    print("\nTẤT CẢ KIỂM THỬ ĐỀU QUA ✅")
