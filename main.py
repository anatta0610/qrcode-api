import qrcode
from io import BytesIO
from PIL import Image
import bcrypt
import secrets
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi import FastAPI, UploadFile, HTTPException, File, Form, Depends
from models import Base, Session, engine, User, Token, History
from datetime import datetime, timedelta
import hashlib
import logging

logger = logging.getLogger("qrcode-api")

# 登录失败锁定: 用户名 -> (连续失败次数, 锁定截止时间)
# 教学版内存实现: 重启即清零, 多进程不共享; 生产环境换 Redis 或 slowapi
login_attempts: dict[str, tuple[int, datetime]] = {}

MAX_FAILED = 5  # 连续失败几次就锁定
LOCK_MINUTES = 15  # 锁定时长

MAX_LOGO_BYTES = 2 * 1024 * 1024  # logo 大小上限: 2MB
MAX_LOGO_PIXELS = 2048  # logo 最长边上限: 超大图也会被缩到约 410px, 纯浪费

Base.metadata.create_all(engine)  # 启动时确保表存在（防呆）

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://codepractice.cn",
        "http://localhost:5173",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization"],
)

security = HTTPBearer(auto_error=False)


def _hash_token(token: str) -> str:
    """token 落库前哈希: 拖库者拿到的是无法直接用的指纹"""
    return hashlib.sha256(token.encode()).hexdigest()


def get_token_row(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """验票：查库、验期，返回 tokens 表那一行"""
    if not credentials:
        raise HTTPException(status_code=401, detail="未登录")
    db = Session()
    row = (
        db.query(Token)
        .filter(Token.token == _hash_token(credentials.credentials))
        .first()
    )
    db.close()
    if not row:
        raise HTTPException(status_code=401, detail="未登录")
    if row.expires_at < datetime.now():
        raise HTTPException(status_code=401, detail="登录已过期")
    return row


def get_current_user(row: Token = Depends(get_token_row)):
    return row.user_id


@app.post("/register", status_code=201)
async def register(
    username: str = Form(), password: str = Form(min_length=8, max_length=72)
):

    db = Session()
    exists = db.query(User).filter(User.username == username).first()
    if exists:
        db.close()
        raise HTTPException(status_code=409, detail="用户名已存在")

    # 哈希后入库；decode 是把 bytes 转回 str，方便 SQLite 存取
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()
    db.add(User(username=username, password_hash=hashed))
    db.commit()
    db.close()
    return {"ok": True}


@app.post("/login")
async def login(username: str = Form(), password: str = Form()):
    now = datetime.now()
    record = login_attempts.get(username)
    if record and record[1] > now:
        raise HTTPException(status_code=429, detail="尝试次数过多，请 15 分钟后再试")

    db = Session()
    user = db.query(User).filter(User.username == username).first()
    # 用户不存在 和 密码错误 返回同一句话：不告诉攻击者到底是哪一步错了
    if not user or not bcrypt.checkpw(password.encode(), user.password_hash.encode()):
        db.close()

        # 不存在的用户也计数: 否则攻击者能用「是否被锁」探测账号存在性
        count = record[0] if record else 0
        count += 1
        if count >= MAX_FAILED:
            login_attempts[username] = (0, now + timedelta(minutes=LOCK_MINUTES))
            logger.warning("登录触发锁定: username=%s", username)
            raise HTTPException(
                status_code=429, detail="尝试次数过多，请 15 分钟后再试"
            )
        login_attempts[username] = (count, now)
        logger.warning("登录失败: username=%s", username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    login_attempts.pop(username, None)  # 登录成功, 清零计数

    token = secrets.token_hex(32)  # 32 字节随机数 → 64 位十六进制
    db.add(
        Token(
            token=_hash_token(token),
            user_id=user.id,
            expires_at=datetime.now() + timedelta(days=7),
        )
    )
    db.commit()
    db.close()
    return {"token": token}


@app.post("/logout")
def logout(row: Token = Depends(get_token_row)):
    db = Session()
    db.delete(row)  # SQLAlchemy 按主键删这一行
    db.commit()
    db.close()
    return {"ok": True}


@app.post("/generate")
async def generate(
    url: str = Form(max_length=2048),  # 第一道锁: 框架层, 长度越界
    width: int = Form(default=256),
    error_correction: str = Form(default="H"),
    color_dark: str = Form(default="#000000"),
    color_light: str = Form(default="#ffffff"),
    logo: UploadFile = File(default=None),
    user_id: int = Depends(get_current_user),
):
    if not 16 <= width <= 2048:
        raise HTTPException(status_code=400, detail="width 必须在 16-2048 之间")
    # 容错级别映射
    ec_map = {
        "L": qrcode.constants.ERROR_CORRECT_L,
        "M": qrcode.constants.ERROR_CORRECT_M,
        "Q": qrcode.constants.ERROR_CORRECT_Q,
        "H": qrcode.constants.ERROR_CORRECT_H,
    }
    ec = ec_map.get(error_correction, qrcode.constants.ERROR_CORRECT_H)

    # 生成二维码
    qr = qrcode.QRCode(
        version=None,
        error_correction=ec,
        box_size=10,
        border=2,
    )
    qr.add_data(url)

    try:
        qr.make(fit=True)
    except ValueError:
        # 容量守门: 内容装不下时库抛 ValueError (fit 算出版本 41, 超上限 40)
        raise HTTPException(
            status_code=400,
            detail="内容超出二维码容量，请缩短网址或降低容错级别",
        )

    img = qr.make_image(
        fill_color=color_dark,
        back_color=color_light,
    ).convert("RGBA")

    # width 是目标边长：先生成自然尺寸，再缩放到精确的 width
    # NEAREST（最近邻）保持黑白格边缘锐利；默认插值会把格子糊掉、影响扫码
    img = img.resize((width, width), Image.NEAREST)

    # Logo 安检三道: 大小 -> 真实性 -> 格式与尺寸
    logo_img = None
    if logo:

        # 只读到上限多 1 字节: 全读完再验大小, 等于请进屋再量尺寸
        content = await logo.read(MAX_LOGO_BYTES + 1)
        if len(content) > MAX_LOGO_BYTES:
            raise HTTPException(status_code=400, detail="logo 文件不能超过 2MB")
        try:
            logo_img = Image.open(BytesIO(content))
            logo_img.load()  # open 是懒加载, load 才真正解码, 假图片在这里现形
        except Exception:
            raise HTTPException(status_code=400, detail="logo 必须是有效的图片文件")
        if logo_img.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
            raise HTTPException(status_code=400, detail="logo 只支持 PNG/JPEG/GIF/WEBP")
        if max(logo_img.size) > MAX_LOGO_PIXELS:
            raise HTTPException(status_code=400, detail="logo 尺寸过大")

        logo_img = logo_img.convert("RGBA")
        qr_size = min(img.size)
        logo_size = int(qr_size * 0.2)
        logo_img = logo_img.resize((logo_size, logo_size))

        # 白色底板
        pad = int(logo_size * 0.1)
        bg = Image.new("RGBA", (logo_size + pad * 2, logo_size + pad * 2), "#ffffff")

        pos = ((qr_size - logo_size) // 2, (qr_size - logo_size) // 2)
        img.paste(bg, (pos[0] - pad, pos[1] - pad), bg)
        img.paste(logo_img, pos, logo_img)

    # 输出图片
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)

    # 保存历史记录
    db = Session()
    db.add(
        History(
            url=url,
            color_dark=color_dark,
            color_light=color_light,
            error_correction=error_correction,
            has_logo=1 if logo else 0,
            user_id=user_id,
        )
    )
    db.commit()
    db.close()

    return StreamingResponse(buf, media_type="image/png")


@app.get("/history")
def history(user_id: int = Depends(get_current_user)):
    db = Session()
    rows = (
        db.query(History)
        .filter(History.user_id == user_id)
        .order_by(History.created_at.desc())
        .limit(20)
        .all()
    )
    db.close()
    return [
        {
            "id": r.id,
            "url": r.url,
            "color_dark": r.color_dark,
            "color_light": r.color_light,
            "error_correction": r.error_correction,
            "has_logo": r.has_logo,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@app.get("/me")
def me(user_id: int = Depends(get_current_user)):
    db = Session()
    user = db.query(User).filter(User.id == user_id).first()
    db.close()
    return {"username": user.username}
