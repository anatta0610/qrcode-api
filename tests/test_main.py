import os
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TEST_DB = "test.db"


@pytest.fixture()
def client(monkeypatch):
    """每个测试都配一个全新数据库 + 测试客户端"""
    # 1. 清掉旧库，建全新测试库（测试绝不碰真实 app.db）
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    engine = create_engine(
        f"sqlite:///{TEST_DB}",
        connect_args={"check_same_thread": False},
    )
    from models import Base

    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)

    # 2. 狸猫换太子：把 main.py 里的 Session 换成测试专用会话
    import main

    main.login_attempts.clear()  # 模块级状态不跨测试泄漏

    monkeypatch.setattr(main, "Session", TestSession)

    # 3. 造一个不发网络、直接在内存里调接口的客户端
    from fastapi.testclient import TestClient

    yield TestClient(main.app)


def _register_and_login(client, username, password="secret123"):
    """helper：注册并登录，返回令牌（扮演一个用户）"""
    r = client.post("/register", data={"username": username, "password": password})
    assert r.status_code == 201
    r = client.post("/login", data={"username": username, "password": password})
    assert r.status_code == 200
    return r.json()["token"]


def test_register_and_login(client):
    # 注册成功：201
    r = client.post("/register", data={"username": "alice", "password": "secret123"})
    assert r.status_code == 201

    # 重复注册：409
    r = client.post("/register", data={"username": "alice", "password": "secret123"})
    assert r.status_code == 409

    # 密码错误：401，且不告诉你是哪一步错
    r = client.post("/login", data={"username": "alice", "password": "wrong"})
    assert r.status_code == 401
    assert r.json()["detail"] == "用户名或密码错误"

    # 登录成功：拿令牌
    r = client.post("/login", data={"username": "alice", "password": "secret123"})
    assert r.status_code == 200
    assert len(r.json()["token"]) == 64


FORM_HEADER = {"Content-Type": "application/x-www-form-urlencoded"}


def test_empty_field_rejected(client):
    """输入校验: 空串与缺字段, 一律框架层 422 拦下 (detail 是数组)"""
    # 五种不完整表单: 三种空串 + 两种缺字段
    for body in [
        b"username=&password=",
        b"username=&password=x",
        b"username=alice&password=",
        b"username=alice",  # 缺 password
        b"password=x",  # 缺 username
    ]:
        r = client.post("/register", content=body, headers=FORM_HEADER)
        assert r.status_code == 422
        # 白屏事故的根: 422 时 detail 是数组, 前端必须只认字符串
        assert isinstance(r.json()["detail"], list)


def test_multi_user_isolation(client):
    """本课核心: alice 的记录, bob 一个都看不到"""
    alice = _register_and_login(client, "alice")
    bob = _register_and_login(client, "bob")

    # alice 生成一张二维码
    r = client.post(
        "/generate",
        data={"url": "https://example.com"},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 200

    # alice 看得见自己的记录
    r = client.get("/history", headers={"Authorization": f"Bearer {alice}"})
    assert r.status_code == 200
    assert len(r.json()) == 1

    # bob 看不见 alice 的记录 (多用户隔离)
    r = client.get("/history", headers={"Authorization": f"Bearer {bob}"})
    assert r.status_code == 200
    assert r.json() == []


def test_token_lifecycle(client):
    alice = _register_and_login(client, "alice")

    # 假令牌: 401
    r = client.get("/me", headers={"Authorization": "Bearer fake-token"})
    assert r.status_code == 401

    # 真令牌能用
    r = client.get("/me", headers={"Authorization": f"Bearer {alice}"})
    assert r.status_code == 200
    assert r.json()["username"] == "alice"

    # 登出后令牌立刻作废
    r = client.post("/logout", headers={"Authorization": f"Bearer {alice}"})
    assert r.status_code == 200
    r = client.get("/me", headers={"Authorization": f"Bearer {alice}"})
    assert r.status_code == 401


def test_expired_token(client):
    import main
    from models import Token

    alice = _register_and_login(client, "alice")

    # 直接把令牌倒拨成已过期 (测试专用手段: 绕过 7 天等待)
    db = main.Session()  # 此时 main.Session 已被换成测试库会话
    row = db.query(Token).filter(Token.token == main._hash_token(alice)).first()
    row.expires_at = datetime.now() - timedelta(seconds=1)
    db.commit()
    db.close()

    r = client.get("/me", headers={"Authorization": f"Bearer {alice}"})
    assert r.status_code == 401
    assert r.json()["detail"] == "登录已过期"


def test_generate_width_exact(client):
    """回归守卫: width 参数必须真正生效 (签名≠行为的教训写成测试)"""
    alice = _register_and_login(client, "alice")
    r = client.post(
        "/generate",
        data={"url": "https://example.com", "width": "128"},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 200
    img = Image.open(BytesIO(r.content))
    assert img.size == (128, 128)


def test_generate_width_range(client):
    """后端法律: width 超范围必须 400, 不许巨型图片拖垮服务器"""
    alice = _register_and_login(client, "alice")
    for bad in ["0", "-1", "99999"]:
        r = client.post(
            "/generate",
            data={"url": "https://example.com", "width": bad},
            headers={"Authorization": f"Bearer {alice}"},
        )
        assert r.status_code == 400


def test_login_lockout(client):
    """连续失败 5 次触发锁定, 锁定期内连正确密码也拒绝"""
    client.post("/register", data={"username": "alice", "password": "secret123"})

    # 前 4 次失败: 照常 401
    for _ in range(4):
        r = client.post("/login", data={"username": "alice", "password": "wrong"})
        assert r.status_code == 401

    # 第 5 次失败: 触发锁定, 改回 429
    r = client.post("/login", data={"username": "alice", "password": "wrong"})
    assert r.status_code == 429

    # 锁定期内正确密码也一样 429, 否则锁定形同虚设
    r = client.post("/login", data={"username": "alice", "password": "secret123"})
    assert r.status_code == 429


def test_password_length(client):
    """密码长度: 短于 8 或长于 72, 一律 422, bcrypt 截断不许发生"""
    # 过短
    r = client.post("/register", data={"username": "alice", "password": "short"})
    assert r.status_code == 422
    # 超长: 73 位密码必须拒绝, 而不是被静默截断成 72 位
    r = client.post("/register", data={"username": "alice", "password": "a" * 73})
    assert r.status_code == 422


def test_url_length_limit(client):
    """url 超 2048 字符: 框架层第一道锁 422"""
    alice = _register_and_login(client, "alice")
    long_url = "https://example.com/" + "a" * 2100
    r = client.post(
        "/generate",
        data={"url": long_url},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 422


def test_qr_capacity_overflow(client):
    """长度合法但超容量: 第二道锁 400, 不许 500"""
    alice = _register_and_login(client, "alice")
    # 约 1520 字节: 长度合法 (2048 内), 但 H 级容量约 1273, 必然溢出
    long_url = "https://example.com/" + "a" * 1500
    r = client.post(
        "/generate",
        data={"url": long_url, "error_correction": "H"},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 400

    # 对照组: 同一网址降到 L 级容量够, 必须成功, 证明守的是容量而不是长度
    r = client.post(
        "/generate",
        data={"url": long_url, "error_correction": "L"},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 200


def _png_bytes(size=(64, 64)):
    """helper: 造一张内存 PNG 字节"""
    img = Image.new("RGBA", size, (255, 0, 0, 255))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_logo_ok(client):
    """回归守卫: 合法 logo 照常工作"""
    alice = _register_and_login(client, "alice")
    r = client.post(
        "/generate",
        data={"url": "https://example.com"},
        files={"logo": ("logo.png", _png_bytes(), "image/png")},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 200


def test_logo_not_image(client):
    """伪装文件: 文本文件说自己是 png 也不行, 必须 400"""
    alice = _register_and_login(client, "alice")
    r = client.post(
        "/generate",
        data={"url": "https://example.com"},
        files={"logo": ("evil.png", b"not an image at all", "image/png")},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 400


def test_logo_too_big(client):
    """超过 2MB 拒绝, 不要求它是真图片 (第一道检先拦)"""
    alice = _register_and_login(client, "alice")
    r = client.post(
        "/generate",
        data={"url": "https://example.com"},
        files={"logo": ("big.png", b"x" * (2 * 1024 * 1024 + 1), "image/png")},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 400


def test_logo_too_large_dimensions(client):
    """合法 PNG 但 3000x3000 超尺寸上限, 必须 400"""
    alice = _register_and_login(client, "alice")
    r = client.post(
        "/generate",
        data={"url": "https://example.com"},
        files={"logo": ("big.png", _png_bytes(size=(3000, 3000)), "image/png")},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert r.status_code == 400


def test_token_stored_hashed(client):
    """令牌永不明文落库: 拖库者拿到的必须是无法直接用的哈希"""
    import hashlib
    import main
    from models import Token

    alice = _register_and_login(client, "alice")

    db = main.Session()
    # 按 SHA-256 指纹查得到这一行, 说明库里存的就是哈希
    row = (
        db.query(Token)
        .filter(Token.token == hashlib.sha256(alice.encode()).hexdigest())
        .first()
    )
    db.close()

    assert row is not None  # 哈希指纹能对上
    assert row.token != alice  # 且库里绝不存在明文 token


def test_cors_methods_tightened(client):
    """收窄证据: 预检响应只允许实际用到的两个方法"""
    r = client.options(
        "/login",
        headers={
            "Origin": "https://codepractice.cn",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://codepractice.cn"
    allow = {m.strip() for m in r.headers["access-control-allow-methods"].split(",")}
    assert allow == {"GET", "POST"}


def test_cors_unknown_origin_rejected(client):
    """未知来源的预检: 响应不带放行头, 浏览器会替我们拦下"""
    r = client.options(
        "/login",
        headers={
            "Origin": "https://evil.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in r.headers


def test_login_failure_logged(client, caplog):
    """失败必须留痕; 密码绝不许进日志"""
    import logging

    client.post("/register", data={"username": "alice", "password": "secret123"})
    with caplog.at_level(logging.WARNING, logger="qrcode-api"):
        client.post("/login", data={"username": "alice", "password": "wrong"})

    assert any("登录失败" in r.message for r in caplog.records)
    # 日志一旦泄露, 记下密码等于制造新的泄密源
    assert all("wrong" not in r.message for r in caplog.records)
