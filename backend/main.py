from fastapi import FastAPI, HTTPException, Request, Depends, Query, Path
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from supabase import create_client, Client
from pydantic import BaseModel, ValidationError, Field
import os
from dotenv import load_dotenv
from typing import Optional, List
from functools import lru_cache
import json
import re
import logging
from math import radians, cos, sin, asin, sqrt
from collections import defaultdict
from datetime import datetime, timezone, timedelta
import asyncio
import aiohttp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

load_dotenv()

# Supabase 設定（環境変数から読み込み）
# FINAL REBUILD: 2026-08-04 - Ensure Vercel deploys latest frontend code
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

# CORS 許可ドメイン（環境変数から読み込み、デフォルトは本番ドメイン）
ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "https://bousai-chatbot.vercel.app,http://localhost:3000"
).split(",")

# デバッグモード（本番環境では False）
DEBUG_MODE = os.getenv("DEBUG_MODE", "false").lower() == "true"

# API キー（認証用）
API_KEY = os.getenv("API_KEY", "bousai-api-key-prod-2024")

# 環境変数が設定されていない場合はエラー
if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("SUPABASE_URL and SUPABASE_KEY environment variables must be set")

if DEBUG_MODE:
    logger.debug(f"SUPABASE_URL is set: {bool(SUPABASE_URL)}")
    logger.debug(f"SUPABASE_KEY is set: {bool(SUPABASE_KEY)}")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# レート制限用ミドルウェア
class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, requests_per_minute: int = 100):
        super().__init__(app)
        self.requests_per_minute = requests_per_minute
        self.request_history = defaultdict(list)  # IP -> [timestamps]

    async def dispatch(self, request: Request, call_next):
        client_ip = request.client.host if request.client else "unknown"
        now = datetime.now()

        # 1分以上古いリクエストを削除
        self.request_history[client_ip] = [
            ts for ts in self.request_history[client_ip]
            if (now - ts).total_seconds() < 60
        ]

        # リクエスト数が制限を超えているかチェック
        if len(self.request_history[client_ip]) >= self.requests_per_minute:
            raise HTTPException(
                status_code=429,
                detail="リクエストが多すぎます。しばらく待ってから再度お試しください。"
            )

        # リクエストを記録
        self.request_history[client_ip].append(now)

        response = await call_next(request)
        return response

# リクエスト/レスポンスモデル
class QuizAnswerRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=100)
    quiz_id: str = Field(..., min_length=1, max_length=100)
    user_answer: str = Field(..., min_length=1, max_length=500)
    category: str = Field(..., min_length=1, max_length=100)

class QuizAnswerResponse(BaseModel):
    is_correct: bool
    correct_answer: str
    score: int
    message: str

class NearbySheltersRequest(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    max_distance: float = Field(default=5, ge=0.1, le=50)  # km（0.1～50km）
    limit: int = Field(default=10, ge=1, le=20)  # 最大20件

app = FastAPI(title="防災チャットボット API")

# セキュアヘッダーミドルウェア
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # XSS対策
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # HSTS（HTTPS強制）
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        # CSP（コンテンツセキュリティポリシー）
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https:; font-src 'self'; connect-src 'self' https://xaqhiexouefcwphjeaao.supabase.co"
        # Referrer Policy
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response

# レート制限ミドルウェアを追加（全エンドポイントに適用）
app.add_middleware(RateLimitMiddleware, requests_per_minute=150)

# セキュアヘッダーミドルウェアを追加
app.add_middleware(SecurityHeadersMiddleware)

# Trusted Host ミドルウェア（ホストヘッダー検証）
# app.add_middleware(TrustedHostMiddleware, allowed_hosts=["*.up.railway.app", "localhost", "127.0.0.1"])

# CORS 設定（厳格化）
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in ALLOWED_ORIGINS],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    max_age=600,
)

# バリデーションエラーをキャッチするカスタム例外ハンドラー
@app.exception_handler(ValidationError)
async def validation_exception_handler(request: Request, exc: ValidationError):
    if DEBUG_MODE:
        logger.debug(f"Validation Error: {exc}")
        return JSONResponse(
            status_code=422,
            content={"detail": exc.errors()}
        )
    else:
        return JSONResponse(
            status_code=422,
            content={"detail": "リクエスト形式が正しくありません"}
        )

# HTTPException のカスタムハンドラー（エラーレスポンス統一）
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    response_content = {"detail": exc.detail}
    if DEBUG_MODE and exc.status_code >= 500:
        response_content["error_type"] = exc.__class__.__name__
    return JSONResponse(
        status_code=exc.status_code,
        content=response_content
    )

# ヘルスチェック
@app.get("/health")
async def health():
    return {"status": "ok"}

# DB 接続を含むヘルスチェック（Supabase の自動一時停止を防ぐため定期アクセスに使う）
@app.get("/health/db")
async def health_db():
    try:
        # 1件だけ読み取る（データは応答に含めない）
        supabase.table("knowledge").select("*").limit(1).execute()
        return {"status": "ok", "db": "ok"}
    except Exception as e:
        # 原因調査用にサーバーログへ出す（応答には詳細を出さない）
        logger.error(f"[DB Health] Supabase query failed: {type(e).__name__}: {e}")
        return JSONResponse(
            status_code=503,
            content={"status": "error", "db": "unavailable"}
        )

# 防災知識取得
@app.get("/api/knowledge")
async def get_knowledge(category: str = Query(None, max_length=100)):
    if category:
        # カテゴリ値の基本検証（許可されたカテゴリのみ）
        valid_categories = ['地震', '洪水', '台風', '火災', '火山', '備蓄', 'ペット防災', 'その他']
        if category not in valid_categories:
            raise HTTPException(status_code=400, detail=f"無効なカテゴリです: {category}")

    query = supabase.table("knowledge").select("*")
    if category:
        query = query.eq("category", category)
    data = query.execute()
    return {"data": data.data}

# クイズ取得
@app.get("/api/quizzes")
async def get_quizzes(category: str = Query(None, max_length=100), difficulty: str = Query(None, max_length=50)):
    valid_categories = ['地震', '洪水', '台風', '火災', '火山', '備蓄', 'その他']
    valid_difficulties = ['easy', 'medium', 'hard']

    if category and category not in valid_categories:
        raise HTTPException(status_code=400, detail=f"無効なカテゴリです: {category}")
    if difficulty and difficulty not in valid_difficulties:
        raise HTTPException(status_code=400, detail=f"無効な難易度です: {difficulty}")

    query = supabase.table("quizzes").select("*")
    if category:
        query = query.eq("category", category)
    if difficulty:
        query = query.eq("difficulty", difficulty)
    data = query.execute()
    return {"data": data.data}

# 避難所取得
@app.get("/api/shelters")
async def get_shelters(latitude: float = None, longitude: float = None):
    query = supabase.table("shelters").select("*")
    data = query.execute()
    return {"data": data.data}

# クイズ回答を記録
@app.post("/api/quiz-answer", response_model=QuizAnswerResponse)
async def submit_quiz_answer(request: QuizAnswerRequest):
    try:
        if DEBUG_MODE:
            logger.debug(f"Received validated request: {request.dict()}")
        # クイズ情報を取得
        quiz_data = supabase.table("quizzes").select("*").eq("id", request.quiz_id).execute()

        if not quiz_data.data:
            raise HTTPException(status_code=404, detail="クイズが見つかりません")

        quiz = quiz_data.data[0]
        correct_answer_raw = quiz.get("correct_answer", "")
        # correct_answer を文字列に変換（整数の場合は選択肢に変換）
        if isinstance(correct_answer_raw, int):
            # 選択肢インデックスの場合、対応する選択肢を取得
            correct_answer = quiz["options"][correct_answer_raw] if correct_answer_raw < len(quiz.get("options", [])) else str(correct_answer_raw)
        else:
            correct_answer = str(correct_answer_raw)

        # 回答判定
        is_correct = request.user_answer == correct_answer
        score = 1 if is_correct else 0

        # スコア記録を保存
        score_record = {
            "session_id": request.session_id,
            "quiz_id": request.quiz_id,
            "user_answer": request.user_answer,
            "correct_answer": correct_answer,
            "is_correct": is_correct,
            "category": request.category,
            "score": score
        }

        supabase.table("quiz_scores").insert(score_record).execute()

        # レスポンス
        message = "正解です！素晴らしい！" if is_correct else f"不正解です。正解は「{correct_answer}」です。"

        return QuizAnswerResponse(
            is_correct=is_correct,
            correct_answer=correct_answer,
            score=score,
            message=message
        )

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        if DEBUG_MODE:
            logger.error(f"Exception: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"エラーが発生しました: {str(e)}")
        else:
            logger.error(f"Exception: {str(e)}")
            raise HTTPException(status_code=500, detail="エラーが発生しました")

# 防災ラボ取得
@app.get("/api/police-tips")
async def get_bousai_lab(category: str = Query(None, max_length=100)):
    try:
        if category:
            # カテゴリ値の基本検証
            valid_categories = ['地震', '洪水', '台風', '火災', '火山', '備蓄', 'ペット防災', 'その他']
            if category not in valid_categories:
                raise HTTPException(status_code=400, detail=f"無効なカテゴリです: {category}")

        query = supabase.table("bousai_lab").select("*")
        if category:
            query = query.eq("category", category)
        query = query.order("order", desc=False)
        data = query.execute()
        return {"data": data.data}
    except Exception as e:
        if DEBUG_MODE:
            logger.error(f"Exception: {str(e)}")
            raise HTTPException(status_code=500, detail=f"防災ラボの取得に失敗しました: {str(e)}")
        else:
            logger.error(f"Exception: {str(e)}")
            raise HTTPException(status_code=500, detail="防災ラボの取得に失敗しました")

# ユーザースコア取得
@app.get("/api/user-scores/{session_id}")
async def get_user_scores(session_id: str = Path(..., min_length=1, max_length=100)):
    try:
        scores = supabase.table("quiz_scores").select("*").eq("session_id", session_id).execute()

        # カテゴリ別スコア集計
        category_stats = {}
        total_correct = 0
        total_questions = len(scores.data)

        for score_record in scores.data:
            category = score_record.get("category", "")
            is_correct = score_record.get("is_correct", False)

            if category not in category_stats:
                category_stats[category] = {"correct": 0, "total": 0}

            category_stats[category]["total"] += 1
            if is_correct:
                category_stats[category]["correct"] += 1
                total_correct += 1

        return {
            "session_id": session_id,
            "total_questions": total_questions,
            "total_correct": total_correct,
            "accuracy": round((total_correct / total_questions * 100), 1) if total_questions > 0 else 0,
            "category_stats": category_stats
        }

    except Exception as e:
        if DEBUG_MODE:
            raise HTTPException(status_code=500, detail=f"エラーが発生しました: {str(e)}")
        else:
            raise HTTPException(status_code=500, detail="エラーが発生しました")

# キャッシュ関数：緊急避難所全件取得
@lru_cache(maxsize=1)
def get_all_shelters_cached():
    """緊急避難所全件をメモリキャッシュ"""
    response = supabase.table("shelters").select("id, \"施設・場所名\", 住所, 緯度, 経度, 地震, 津波, 洪水, 高潮, \"崖崩れ、土石流及び地滑り\", \"大規模な火事\", \"火山現象\", ペット対応").execute()
    return response.data if response.data else []

# キャッシュ関数：指定避難所全件取得
@lru_cache(maxsize=1)
def get_all_designated_shelters_cached():
    """指定避難所全件をメモリキャッシュ"""
    shelters_designated = []
    page = 0
    while True:
        start = page * 1000
        end = start + 1000
        response = supabase.table("shelters_指定").select("id, \"施設・場所名\", 住所, 緯度, 経度, 受入対象者").order("id", desc=False).range(start, end).execute()
        if not response.data:
            break
        shelters_designated.extend(response.data)
        if len(response.data) < 1000:
            break
        page += 1
    return shelters_designated

# 距離計算（Haversine formula）
def calculate_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    2点間の距離を計算（単位：km）
    """
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat/2)**2 + cos(lat1) * cos(lat2) * sin(dlon/2)**2
    c = 2 * asin(sqrt(a))
    r = 6371  # 地球の半径（km）
    return c * r

# 近くの避難所を検索
@app.post("/api/shelters/nearby")
async def get_nearby_shelters(request: NearbySheltersRequest):
    try:
        # 緊急避難所データを取得（キャッシュ）
        shelters = get_all_shelters_cached()

        shelters_with_distance = []

        # 緊急避難所から検索
        if shelters:
            for shelter in shelters:
                distance = calculate_distance(
                    request.latitude,
                    request.longitude,
                    float(shelter["緯度"]),
                    float(shelter["経度"])
                )

                # max_distance 以内のみ
                if distance <= request.max_distance:
                    shelter_copy = shelter.copy()
                    shelter_copy["distance"] = round(distance, 2)
                    shelter_copy["shelter_type"] = "緊急"
                    shelters_with_distance.append(shelter_copy)

        # 緊急避難所が見つからない場合は指定避難所を検索
        if not shelters_with_distance:
            if DEBUG_MODE:
                logger.debug("緊急避難所が見つかりませんでした。指定避難所を検索します。")
            # 指定避難所を全件取得（キャッシュ）
            shelters_designated = get_all_designated_shelters_cached()

            if DEBUG_MODE:
                logger.debug(f"指定避難所合計データ数: {len(shelters_designated) if shelters_designated else 0}")
                if shelters_designated and len(shelters_designated) > 0:
                    first_id = shelters_designated[0].get("id", "?")
                    last_id = shelters_designated[-1].get("id", "?")
                    logger.debug(f"指定避難所の範囲: id {first_id} ～ id {last_id}")

            if shelters_designated:
                found_count = 0
                for shelter in shelters_designated:
                    distance = calculate_distance(
                        request.latitude,
                        request.longitude,
                        float(shelter["緯度"]),
                        float(shelter["経度"])
                    )

                    # max_distance 以内のみ
                    if distance <= request.max_distance:
                        found_count += 1
                        shelter_copy = shelter.copy()
                        shelter_copy["distance"] = round(distance, 2)
                        shelter_copy["shelter_type"] = "指定"
                        # 指定避難所の場合は災害対応情報を削除
                        disaster_keys = ['地震', '津波', '洪水', '高潮', '崖崩れ、土石流及び地滑り', 'ペット対応']
                        for key in disaster_keys:
                            shelter_copy.pop(key, None)
                        shelters_with_distance.append(shelter_copy)

                if DEBUG_MODE:
                    logger.debug(f"指定避難所から {found_count} 件見つかりました（検索距離: {request.max_distance}km）")

        # 距離でソート（近い順）
        shelters_with_distance.sort(key=lambda x: x["distance"])

        # limit で制限
        result = shelters_with_distance[:request.limit]

        return {
            "data": result,
            "count": len(result),
            "user_latitude": request.latitude,
            "user_longitude": request.longitude
        }

    except Exception as e:
        if DEBUG_MODE:
            logger.error(f"Exception: {str(e)}")
            raise HTTPException(status_code=500, detail=f"エラーが発生しました: {str(e)}")
        else:
            logger.error(f"Exception: {str(e)}")
            raise HTTPException(status_code=500, detail="エラーが発生しました")

async def log_access(request: Request, endpoint: str):
    """ユーザーのアクセスを logs テーブルに記録（バックグラウンド）"""
    try:
        logger.info(f"[IP Logging] Starting for endpoint: {endpoint}")
        # ユーザーの真の IP を取得（X-Forwarded-For ヘッダーを優先）
        client_ip = request.headers.get("X-Forwarded-For", "")
        if client_ip:
            client_ip = client_ip.split(",")[0].strip()
        else:
            client_ip = request.client.host if request.client else "unknown"
        logger.info(f"[IP Logging] Client IP: {client_ip}")

        # 日本時刻（JST）を取得
        jst = timezone(timedelta(hours=9))
        timestamp = datetime.now(jst)

        logger.info(f"[IP Logging] Fetching geolocation from ip-api.com")
        country = region = city = ''

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f'http://ip-api.com/json/{client_ip}', timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    logger.info(f"[IP Logging] ip-api.com response: {resp.status}")
                    if resp.status == 200:
                        geo_data = await resp.json()
                        country = geo_data.get('country', '')
                        region = geo_data.get('regionName', '')
                        city = geo_data.get('city', '')
                        logger.info(f"[IP Logging] Geo data: {country}, {region}, {city}")
                    else:
                        logger.error(f"[IP Logging] ip-api.com error: HTTP {resp.status}")
        except Exception as e:
            logger.error(f"[IP Logging] aiohttp error: {str(e)}")

        logger.info(f"[IP Logging] Inserting to Supabase")
        supabase.table("logs").insert({
            "ip_address": client_ip,
            "endpoint": endpoint,
            "country": country,
            "region": region,
            "city": city,
            "timestamp": timestamp.isoformat()
        }).execute()
        logger.info(f"[IP Logging] Success!")
    except Exception as e:
        logger.error(f"[IP Logging] FATAL: {str(e)}")

# プロキシエンドポイント（API キー隠蔽）
@app.post("/api/proxy")
async def proxy(request: Request):
    """
    フロントエンドからのリクエストをプロキシ
    バックエンド内で API キーを管理して Supabase にアクセス
    """
    endpoint = None
    try:
        body = await request.json()
        endpoint = body.get("endpoint")
        params = body.get("params", {})

        # バックグラウンドで IP ロギングを実行
        asyncio.create_task(log_access(request, endpoint))

        if endpoint == "/quizzes":
            category = params.get("category")
            difficulty = params.get("difficulty")

            valid_categories = ['地震', '洪水', '台風', '火災', '火山', '備蓄', 'その他']
            valid_difficulties = ['easy', 'medium', 'hard']

            if category and category not in valid_categories:
                raise HTTPException(status_code=400, detail=f"無効なカテゴリです: {category}")
            if difficulty and difficulty not in valid_difficulties:
                raise HTTPException(status_code=400, detail=f"無効な難易度です: {difficulty}")

            query = supabase.table("quizzes").select("*")
            if category:
                query = query.eq("category", category)
            if difficulty:
                query = query.eq("difficulty", difficulty)
            data = query.execute()
            return {"data": data.data}

        elif endpoint == "/knowledge":
            category = params.get("category")

            if category:
                valid_categories = ['地震', '洪水', '台風', '火災', '火山', '備蓄', 'ペット防災', 'その他']
                if category not in valid_categories:
                    raise HTTPException(status_code=400, detail=f"無効なカテゴリです: {category}")

            query = supabase.table("knowledge").select("*")
            if category:
                query = query.eq("category", category)
            data = query.execute()
            return {"data": data.data}

        elif endpoint == "/shelters":
            latitude = params.get("latitude")
            longitude = params.get("longitude")
            max_distance = params.get("max_distance", 5)
            limit = params.get("limit", 10)

            nearby_shelters_request = NearbySheltersRequest(
                latitude=latitude,
                longitude=longitude,
                max_distance=max_distance,
                limit=limit
            )

            return await get_nearby_shelters(nearby_shelters_request)

        elif endpoint == "/police-tips":
            category = params.get("category")
            valid_categories = ['防災', '救助', '危機管理', '避難所', '避難訓練', '救命法', 'ペット防災', 'その他']

            if category and category not in valid_categories:
                raise HTTPException(status_code=400, detail=f"不正なカテゴリです: {category}")

            query = supabase.table("bousai_lab").select("*")
            if category:
                query = query.eq("category", category)
            query = query.order("order", desc=False)
            data = query.execute()
            return {"data": data.data}

        elif endpoint == "/quiz-answer":
            session_id = params.get("session_id")
            quiz_id = params.get("quiz_id")
            user_answer = params.get("user_answer")
            category = params.get("category")

            quiz_answer_request = QuizAnswerRequest(
                session_id=session_id,
                quiz_id=quiz_id,
                user_answer=user_answer,
                category=category
            )

            return await submit_quiz_answer(quiz_answer_request)

        else:
            raise HTTPException(status_code=400, detail="不正なエンドポイント")

    except Exception as e:
        if DEBUG_MODE:
            logger.error(f"Proxy error: {str(e)}")
            raise HTTPException(status_code=500, detail=f"プロキシエラー: {str(e)}")
        else:
            logger.error(f"Proxy error: {str(e)}")
            raise HTTPException(status_code=500, detail="エラーが発生しました")
    finally:
        if endpoint:
            asyncio.create_task(log_access(request, endpoint))

async def log_access(request: Request, endpoint: str):
    """ユーザーのアクセスを logs テーブルに記録（バックグラウンド）"""
    try:
        logger.info(f"[IP Logging] Starting for endpoint: {endpoint}")
        client_ip = request.headers.get("X-Forwarded-For", "")
        if client_ip:
            client_ip = client_ip.split(",")[0].strip()
        else:
            client_ip = request.client.host if request.client else "unknown"
        logger.info(f"[IP Logging] Client IP: {client_ip}")

        jst = timezone(timedelta(hours=9))
        timestamp = datetime.now(jst)

        logger.info(f"[IP Logging] Fetching geolocation from ip-api.com")
        country = region = city = ''

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f'http://ip-api.com/json/{client_ip}', timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    logger.info(f"[IP Logging] ip-api.com response: {resp.status}")
                    if resp.status == 200:
                        geo_data = await resp.json()
                        country = geo_data.get('country', '')
                        region = geo_data.get('regionName', '')
                        city = geo_data.get('city', '')
                        logger.info(f"[IP Logging] Geo data: {country}, {region}, {city}")
                    else:
                        logger.error(f"[IP Logging] ip-api.com error: HTTP {resp.status}")
        except Exception as e:
            logger.error(f"[IP Logging] aiohttp error: {str(e)}")

        logger.info(f"[IP Logging] Inserting to Supabase")
        supabase.table("logs").insert({
            "ip_address": client_ip,
            "endpoint": endpoint,
            "country": country,
            "region": region,
            "city": city,
            "timestamp": timestamp.isoformat()
        }).execute()
        logger.info(f"[IP Logging] Success!")
    except Exception as e:
        logger.error(f"[IP Logging] FATAL: {str(e)}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)