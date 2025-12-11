import json
import requests
import time
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config['SECRET_KEY'] = 'price_judge_pro_secret_key' # 보안 키 (임의 설정)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///users.db' # 데이터베이스 파일명
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'


# [중요] 네이버 개발자 센터 API 키 입력

NAVER_CLIENT_ID = "1mD8XKi8DQk6LSlrsEyw"

NAVER_CLIENT_SECRET = "zRU0bfIcPr"
# [자료구조 1] 캐시 메모리 (Hash Map for LRU Cache)
# 구조: { '검색어': {'data': [결과리스트], 'time': 저장시간} }
search_cache = {}

# [자료구조 2] 세션 스택 (비로그인용 LIFO)
history_stack = []


# [DB 모델 설계] (User & SearchHistory)

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    password = db.Column(db.String(150), nullable=False)
    histories = db.relationship('SearchHistory', backref='owner', lazy=True)

class SearchHistory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_name = db.Column(db.String(100), nullable=False)
    user_price = db.Column(db.Integer, nullable=False)
    grade = db.Column(db.String(50), nullable=False)
    date = db.Column(db.DateTime, default=datetime.utcnow)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# [핵심 알고리즘 함수들]


# [알고리즘 1] 노이즈 필터링 (String Matching)
def is_valid_product(title):
    # 1. 묶음 상품 기호 '+' 제거
    if '+' in title: return False
    
    # 2. 제외할 키워드 (렌탈, 악세서리 등)
    bad_keywords = ['렌탈', '대여', '월', '납부', '약정', '인수', '초기비용', '가입', '개월', 
                    '케이스', '필름', '거치대', '스트랩', '강화유리', '커버', '파우치', '단품', '박스', '수리', '교체', '배터리', '펜촉']
    
    for word in bad_keywords:
        if word in title: return False
    return True

# [알고리즘 2] 캐싱 + API 페이징 수집 (Data Collection)
def get_naver_products_with_cache(keyword):
    current_time = datetime.now()
    
    # 1. 캐시 확인 (5분 이내 데이터면 재사용)
    if keyword in search_cache:
        if current_time - search_cache[keyword]['time'] < timedelta(minutes=5):
            print(f"🚀 [Cache Hit] '{keyword}' 메모리 로드")
            return search_cache[keyword]['data']

    # 2. API 호출 (캐시 없거나 만료됨)
    print(f"🌐 [API Call] '{keyword}' 실시간 수집 시작")
    data = []
    url = "https://openapi.naver.com/v1/search/shop.json"
    headers = {"X-Naver-Client-Id": NAVER_CLIENT_ID, "X-Naver-Client-Secret": NAVER_CLIENT_SECRET}
    
    # 3페이지(300개)까지 수집하여 표본 확보
    for page in range(3): 
        params = {"query": keyword, "display": 100, "start": (page*100)+1, "sort": "sim"}
        try:
            res = requests.get(url, headers=headers, params=params)
            if res.status_code == 200:
                items = res.json().get('items', [])
                if not items: break
                for item in items:
                    title = item['title'].replace('<b>', '').replace('</b>', '')
                    try:
                        price = int(item['lprice'])
                        # 노이즈 필터링 및 가격 하한선(5000원) 적용
                        if not is_valid_product(title): continue 
                        if price < 5000: continue 
                        
                        data.append({'title': title, 'price': price, 'link': item['link'], 'image': item['image']})
                    except: continue
            time.sleep(0.1) # API 보호용 딜레이
        except: break
    
    # 3. 캐시 저장 (LRU 관리: 20개 넘으면 오래된 것 삭제)
    if len(search_cache) > 20:
        search_cache.pop(next(iter(search_cache)))
    search_cache[keyword] = {'data': data, 'time': current_time}
    
    return data

# [알고리즘 3] 퀵 정렬 (Quick Sort)
def quick_sort_obj(arr):
    if len(arr) <= 1: return arr
    pivot = arr[len(arr)//2]['price']
    lesser = [x for x in arr if x['price'] < pivot]
    equal = [x for x in arr if x['price'] == pivot]
    greater = [x for x in arr if x['price'] > pivot]
    return quick_sort_obj(lesser) + equal + quick_sort_obj(greater)

# [알고리즘 4] 하이브리드 필터링 (IQR + Median Limit)
def filter_outliers_obj(sorted_data):
    n = len(sorted_data)
    if n < 5: return sorted_data, 0, 0
    
    prices = [x['price'] for x in sorted_data]
    median = prices[n // 2]
    q1, q3 = prices[n // 4], prices[(n * 3) // 4]
    iqr = q3 - q1
    
    iqr_lower = q1 - (1.5 * iqr)
    iqr_upper = q3 + (1.5 * iqr)
    median_limit = median * 0.4 # 중위값의 40% 미만 강제 제거
    
    # 최종 하한선: 더 엄격한(높은) 값을 선택
    final_lower = max(iqr_lower, median_limit)
    final_upper = iqr_upper
    
    clean = [x for x in sorted_data if final_lower <= x['price'] <= final_upper]
    return clean, final_lower, final_upper

# [알고리즘 5] 이진 탐색 (Rank Search)
def binary_search_rank(data, target_price):
    low, high = 0, len(data) - 1
    while low <= high:
        mid = (low + high) // 2
        if data[mid]['price'] < target_price: low = mid + 1
        else: high = mid - 1
    return int(((low + 1) / len(data)) * 100)

# [알고리즘 6] Chart.js용 데이터 전처리 (Binning)
def process_chart_data(clean_data):
    if not clean_data: return []
    prices = [x['price'] for x in clean_data]
    min_p, max_p = min(prices), max(prices)
    
    bin_count = 20
    step = (max_p - min_p) / bin_count
    if step == 0: step = 1
    
    bins = {}
    for i in range(bin_count + 1):
        # 라벨을 "만 원" 단위로 보기 좋게 포맷팅
        s_val = int(min_p + (i * step))
        e_val = int(min_p + ((i+1) * step))
        label = f"{int(s_val/10000)}~{int(e_val/10000)}만"
        bins[i] = {'label': label, 'count': 0, 'products': []}
        
    for item in clean_data:
        idx = int((item['price'] - min_p) / step)
        if idx > bin_count: idx = bin_count
        bins[idx]['count'] += 1
        bins[idx]['products'].append(item)
        
    # 데이터가 있는 구간만 리스트로 반환
    return [v for k, v in bins.items() if v['count'] > 0]


# [라우팅] View Functions


@app.route('/', methods=['GET', 'POST'])
def index():
    result = None
    error_msg = None
    
    # 템플릿에 전달할 기본값 (검색창 유지용)
    last_keyword = ""
    last_price = ""
    
    # 1. POST 요청 (메인에서 검색 버튼 클릭)
    if request.method == 'POST':
        item_name = request.form.get('item_name')
        try: 
            user_price = int(request.form.get('price'))
            last_keyword = item_name
            last_price = user_price
        except: 
            return render_template('index.html', error="가격은 숫자로 입력하세요", history=history_stack[::-1], last_keyword="", last_price="")

    # 2. GET 요청 (재검색 링크 클릭)
    elif request.method == 'GET' and request.args.get('re_search'):
        item_name = request.args.get('re_search')
        try: 
            user_price = int(request.args.get('price', 0))
            last_keyword = item_name
            last_price = user_price
        except: 
            user_price = 0
            last_keyword = item_name
            
    # 3. 처음 접속 시
    else:
        return render_template('index.html', result=None, history=history_stack[::-1], last_keyword="", last_price="")

    # --- 공통 분석 로직 ---
    if item_name:
        # 1. 데이터 수집
        raw_data = get_naver_products_with_cache(item_name)
        
        if len(raw_data) < 5:
            error_msg = "검색 결과가 부족하거나 API 설정 오류입니다."
        else:
            # 2. 정렬 및 필터링
            sorted_data = quick_sort_obj(raw_data)
            clean_data, low, high = filter_outliers_obj(sorted_data)
            
            if clean_data:
                # 3. 분석 및 추천
                percentile = binary_search_rank(clean_data, user_price)
                std_idx = int(len(clean_data) * 0.35) # 상위 35% 지점 (가성비)
                
                # 등급 판정
                grade = "적정 가격"
                if user_price < low: grade = "🚨 사기 의심"
                elif user_price > high: grade = "👿 바가지 주의"
                elif percentile <= 20: grade = "💎 꿀매물 (상위 20%)"

                # 4. 로그인 시 DB 저장 (POST 요청일 때만)
                if request.method == 'POST' or request.args.get('save') == 'true':
                    if current_user.is_authenticated:
                        new_history = SearchHistory(item_name=item_name, user_price=user_price, grade=grade, owner=current_user)
                        db.session.add(new_history)
                        db.session.commit()
                    
                    # 비로그인 시 스택 저장
                    history_stack.append({'name': item_name, 'price': user_price, 'grade': grade})
                    if len(history_stack) > 5: history_stack.pop(0)

                # 5. 결과 패키징
                result = {
                    "name": item_name,
                    "price": f"{user_price:,}",
                    "percentile": percentile,
                    "grade": grade,
                    "chart_data": json.dumps(process_chart_data(clean_data)), # Chart.js용 데이터
                    "user_price_raw": user_price,
                    "total": len(raw_data),
                    "valid": len(clean_data),
                    "min_price": f"{clean_data[0]['price']:,}",
                    "max_price": f"{clean_data[-1]['price']:,}",
                    "rec_cheap": clean_data[0],
                    "rec_std": clean_data[std_idx]
                }
            else: error_msg = "모든 데이터가 이상치로 분류되었습니다."

    return render_template('index.html', 
                           result=result, 
                           error=error_msg, 
                           history=history_stack[::-1],
                           last_keyword=last_keyword,
                           last_price=last_price)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        if User.query.filter_by(username=username).first():
            flash('이미 존재하는 아이디입니다.')
            return redirect(url_for('register'))
            
        # 호환성 좋은 해싱 방식 (pbkdf2:sha256)
        hashed_pw = generate_password_hash(password, method='pbkdf2:sha256')
        new_user = User(username=username, password=hashed_pw)
        
        db.session.add(new_user)
        db.session.commit()
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        
        if user and check_password_hash(user.password, password):
            login_user(user)
            return redirect(url_for('index'))
        else:
            flash('아이디 또는 비밀번호가 틀렸습니다.')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/mypage')
@login_required
def mypage():
    # 최신순 정렬하여 가져오기
    my_histories = SearchHistory.query.filter_by(owner=current_user).order_by(SearchHistory.date.desc()).all()
    return render_template('mypage.html', histories=my_histories, name=current_user.username)

if __name__ == '__main__':
    with app.app_context():
        db.create_all() # DB 자동 생성
    app.run(debug=True)