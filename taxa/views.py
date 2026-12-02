from django.shortcuts import render, redirect
from taxa.utils import *
from django.http import HttpResponse, JsonResponse, HttpResponseBadRequest
import json
from conf.settings import env, MEDIA_URL, SOLR_PREFIX
import pymysql
import pandas as pd
import numpy as np
import math
import re
import os
import datetime
from taxa.models import SearchStat
import time
import requests
from django.db.models import F
from django.utils import timezone, translation
from django.core.mail import send_mail
import threading
from django.template.loader import render_to_string
import html
from django.utils.translation import get_language, gettext
from pages.utils import verify_turnstile
import uuid
import logging
from concurrent.futures import ThreadPoolExecutor
from django.core.cache import cache
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from taxa.catalogue_generator import (
    get_catalogue_df, count_catalogue_taxa, parse_options, build_docx, build_xlsx,
    get_catalogue_df_by_taxon_ids, 
)


search_facet = { "kingdom": { 
                'type': 'terms',
                'field': 'kingdom',
                'mincount': 1,
                'limit': -1,
                'offset': 0,
                "facet": {"taxon_id": {
                        'type': 'terms',
                        'field': 'taxon_id',
                        'mincount': 1,
                        'limit': 0,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': True
                  }}
                },
                "status": { 
                'type': 'terms',
                'field': 'status',
                'mincount': 1,
                'limit': -1,
                'offset': 0,
                "facet": {"taxon_id": {
                        'type': 'terms',
                        'field': 'taxon_id',
                        'mincount': 1,
                        'limit': 0,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': True
                  }}
                },
                "rank_id": { 
                'type': 'terms',
                'field': 'rank_id',
                'mincount': 1,
                'limit': -1,
                'offset': 0,
                "facet": {"taxon_id": {
                        'type': 'terms',
                        'field': 'taxon_id',
                        'mincount': 1,
                        'limit': 0,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': True
                  }}
                },
                "is_endemic": { 
                'type': 'terms',
                'field': 'is_endemic',
                'mincount': 1,
                'limit': -1,
                'offset': 0,
                "facet": {"taxon_id": {
                        'type': 'terms',
                        'field': 'taxon_id',
                        'mincount': 1,
                        'limit': 0,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': True
                  }}
                },
                "alien_type": { 
                'type': 'terms',
                'field': 'alien_type',
                'mincount': 1,
                'limit': -1,
                'offset': 0,
                "facet": {"taxon_id": {
                        'type': 'terms',
                        'field': 'taxon_id',
                        'mincount': 1,
                        'limit': 0,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': True
                  }}
                },
            }


class NpEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super(NpEncoder, self).default(obj)
    

db_settings = {
    "host": env('DB_HOST'),
    "port": int(env('DB_PORT')),
    "user": env('DB_USER'),
    "password": env('DB_PASSWORD'),
    "db": env('DB_DBNAME'),
}


logger = logging.getLogger(__name__)

# ========== 離線產檔 / 寄信請求的防濫用 ==========

# 背景工作池：每個 gunicorn worker 最多同時跑 2 個離線產檔，其餘排隊（原本每個請求都開新 thread、沒有上限）
OFFLINE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='offline')

# 頻率限制（每個時間窗內的上限）
OFFLINE_LIMIT_WINDOW = 60 * 60     # 1 小時
OFFLINE_LIMIT_PER_IP = 10          # 同一 IP 最多送出幾次離線請求
OFFLINE_LIMIT_PER_EMAIL = 10       # 同一信箱最多收幾封


def get_client_ip(request):
    # Traefik 會丟掉使用者自帶的 X-Forwarded-For 並寫入真實 IP，nginx 再附加 Traefik 的 IP，所以取第一個
    xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '')


def _over_limit(key, limit):
    """計數 +1，超過上限回傳 True"""
    cache.add(key, 0, OFFLINE_LIMIT_WINDOW)
    try:
        count = cache.incr(key)
    except ValueError:  # key 剛好過期
        cache.set(key, 1, OFFLINE_LIMIT_WINDOW)
        count = 1
    return count > limit


def check_offline_request(request):
    """離線寄信請求共用檢查。通過回傳 None，否則回傳 JsonResponse（前端依 reason 顯示訊息）"""
    if not verify_turnstile(request.POST.get('cf-turnstile-response')):
        return JsonResponse({'status': 'fail', 'reason': 'turnstile'}, status=400)
    email = (request.POST.get('download_email') or '').strip()
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({'status': 'fail', 'reason': 'email'}, status=400)
    if _over_limit(f'offline:ip:{get_client_ip(request)}', OFFLINE_LIMIT_PER_IP) or \
       _over_limit(f'offline:email:{email.lower()}', OFFLINE_LIMIT_PER_EMAIL):
        return JsonResponse({'status': 'fail', 'reason': 'rate_limit'}, status=429)
    return None


def submit_offline(fn, *args):
    """丟進背景工作池執行，例外寫進 log（避免 thread 內錯誤無聲消失）"""
    def run():
        try:
            fn(*args)
        except Exception:
            logger.exception('offline task failed: %s', fn.__name__)
    OFFLINE_EXECUTOR.submit(run)


# 舊網站redirect
def redirect_taicol(request):
    if request.method == 'GET':
        namecode = request.GET.get('namecode')
        original_name = request.GET.get('original_name')
        conn = pymysql.connect(**db_settings)
        query = '''
            select distinct(atu.taxon_id) from api_namecode anc 
            JOIN api_taxon_usages atu ON atu.taxon_name_id = anc.taxon_name_id
            where anc.namecode = %s and atu.is_deleted != 1;
            '''
        with conn.cursor() as cursor:
            cursor.execute(query, (namecode,))
            taxon_id = cursor.fetchall()
            taxon_id = [t[0] for t in taxon_id]
            if len(taxon_id) == 1:
                taxon_id = taxon_id[0]
                return redirect('taxon', taxon_id=taxon_id) 
            else:
                query = '''
                    select distinct(tn.name) from api_namecode anc 
                    JOIN taxon_names tn ON tn.id = anc.taxon_name_id
                    where anc.namecode = %s and tn.deleted_at is null and tn.is_publish = 1;
                '''
                with conn.cursor() as cursor:
                    cursor.execute(query, (namecode,))
                    names = cursor.fetchall()
                    names = [t[0] for t in names]
                    # 如果有回傳 則用這個學名查 若沒有回傳則用TaiCOL原始的name去查
                    if len(names) == 1:
                        names = names[0]
                        return redirect('/catalogue?status=accepted&status=not-accepted&status=misapplied&keyword={}'.format(names)) 
                    else:
                        return redirect('/catalogue?status=accepted&status=not-accepted&status=misapplied&keyword={}'.format(original_name)) 



def send_download_request(request):
    if error := check_offline_request(request):
        return error
    submit_offline(download_search_results_offline, request)
    return JsonResponse({"status": 'success'}, safe=False)


def download_search_results_offline(request):
    req = request.POST
    file_format = req.get('file_format','csv')

    solr_query_list, is_chinese, boost_query = get_conditioned_solr_search(req)
    df = return_download_file_by_solr(solr_query_list, is_chinese, boost_query, get_search_sort(req, is_chinese))

    now = datetime.datetime.now()+datetime.timedelta(hours=8)
    if file_format == 'json':
        df_file_name = f'taicol_download_{now.strftime("%Y%m%d%H%M%s")}.json'
        compression_options = dict(method='zip', archive_name=df_file_name)
        zip_file_name = df_file_name.replace(".json", f"_{uuid.uuid4().hex}.zip")  # 加隨機碼：避免同秒覆蓋、檔名被猜到
        df.to_json(f'/tc-web-volumes/media/download/{zip_file_name}', orient='records', compression=compression_options)

    else:
        df_file_name = f'taicol_download_{now.strftime("%Y%m%d%H%M%s")}.csv'
        compression_options = dict(method='zip', archive_name=df_file_name)
        zip_file_name = df_file_name.replace(".csv", f"_{uuid.uuid4().hex}.zip")  # 加隨機碼：避免同秒覆蓋、檔名被猜到
        df.to_csv(f'/tc-web-volumes/media/download/{zip_file_name}', compression=compression_options, index=False, escapechar='\\')

    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'
    download_url = scheme + "://" + request.META['HTTP_HOST']+ MEDIA_URL + os.path.join('download', zip_file_name)

    email_body = render_to_string('taxa/download.html', {'download_url': download_url, })
    send_mail('[TaiCOL] 下載資料', email_body, 'no-reply@taicol.tw', [req.get('download_email')])


def download_search_results(request):
    req = request.POST
    file_format = req.get('file_format','csv')

    solr_query_list, is_chinese, boost_query = get_conditioned_solr_search(req)
    df = return_download_file_by_solr(solr_query_list, is_chinese, boost_query, get_search_sort(req, is_chinese))

    now = datetime.datetime.now()+datetime.timedelta(hours=8)

    if file_format == 'json':
        response = HttpResponse(content_type="application/json")
        response['Content-Disposition'] =  f'attachment; filename=taicol_download_{now.strftime("%Y%m%d%H%M%s")}.json'
        df.to_json(response, orient='records')
    else:
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] =  f'attachment; filename=taicol_download_{now.strftime("%Y%m%d%H%M%s")}.csv'
        df.to_csv(response, index=False, escapechar='\\')

    return response


def get_autocomplete_taxon_by_solr(request):

    translation.activate(request.GET.get('lang'))

    names = '[]'
    keyword_reg = ''

    query_list = []
    query_list.append('is_deleted:false')

    # 這邊是一定要加的 在網站的查詢一律只回傳 is_in_taiwan=1 的資料
    if not request.GET.get('from') == 'nametool':
        query_list.append('is_in_taiwan:true')

    if keyword := request.GET.get('keyword','').strip():

        if request.GET.get('with_cultured') != 'on':
            query_list.append('-is_cultured:true')

        if request.GET.get('lin_rank') == 'on':
            query_list.append('rank_id:(50 OR 49 OR 3 OR 12 OR 18 OR 22 OR 26 OR 30 OR 34 OR 35 OR 36 OR 37 OR 38 OR 39 OR 40 OR 41 OR 42 OR 43 OR 44 OR 45 OR 46)')

        if request.GET.get('with_not_official') == 'off':
            query_list.append('not_official:false')

        keyword = unicode_to_plain(keyword)

        keyword_wo_rank = remove_rank_char(keyword)
        # 與 catalogue 搜尋一致：先跳脫再組 regex，避免 / ( ) 等字元跳出或改變 regex
        keyword_wo_rank_reg = process_text_variants(escape_solr_query(keyword_wo_rank))

        keyword = html.unescape(keyword)

        keyword_reg = escape_solr_query(keyword)
        keyword_reg = process_text_variants(keyword_reg)

        keyword_reg_ = ''
        for j in keyword_reg:
            keyword_reg_ += f"[{j.upper()}{j.lower()}]" if is_alpha(j) else j

        keyword_wo_rank_reg_ = ''
        for j in keyword_wo_rank_reg:
            keyword_wo_rank_reg_ += f"[{j.upper()}{j.lower()}]" if is_alpha(j) else j


    ds = []
    if keyword_reg:

        taxa_str = f'''search_name:{solr_quote(keyword)}^5 OR search_name_wo_rank:{solr_quote(keyword_wo_rank)}^5
                OR search_name:/{keyword_reg_}.*/^4 OR search_name_wo_rank:/{keyword_wo_rank_reg_}.*/^4
                OR search_name:/{keyword_reg_}/^3 OR search_name_wo_rank:/{keyword_wo_rank_reg_}/^3
                OR search_name:/{keyword_reg_}.*/^2 OR search_name_wo_rank:/{keyword_wo_rank_reg_}.*/^2
                OR search_name:/.*{keyword_reg_}.*/^1 OR search_name_wo_rank:/.*{keyword_wo_rank_reg_}.*/^1
                OR search_name:/.*{keyword_reg_}.*/ OR search_name_wo_rank:/.*{keyword_wo_rank_reg_}.*/'''

        # 用 params 交給 requests 編碼，避免 & # % + 等字元注入額外 Solr 參數或截斷網址
        params = [('q.op', 'OR'), ('q', taxa_str)] + [('fq', fq) for fq in query_list] + [('rows', 50)]
        response = requests.get(f'{SOLR_PREFIX}taxa/select', params=params)
        taxa_list = response.json()['response']['docs']

        ds = pd.DataFrame(taxa_list)


        if len(ds):

            lack_cols = [k for k in  ['taxon_id', 'simple_name','formatted_accepted_name' , 'formatted_search_name', 'common_name_c', 'alternative_name_c','status'] if k not in ds.keys()]

            for c in lack_cols:
                ds[c] = ''
            
            ds = ds[['taxon_id', 'simple_name', 'formatted_search_name', 'formatted_accepted_name', 'common_name_c', 'alternative_name_c','status']]
            ds = ds.drop_duplicates().reset_index(drop=True)

            ds = ds.replace({None: '', np.nan: ''})

            for i in ds.index:
                row = ds.iloc[i]
                name_c_str = row.common_name_c
                if row.alternative_name_c:
                    name_c_str += ',' + row.alternative_name_c

                if name_c_str:
                    ds.loc[i, 'text'] = row.formatted_accepted_name + ' ' + name_c_str
                else:
                    ds.loc[i, 'text'] = row.formatted_accepted_name 

            if get_language() == 'en-us':
                ds['text'] = ds.apply(lambda x: x['formatted_search_name'] + f" ({name_status_map[x['status']]} {x['text']})" if x['status'] != 'accepted' else x['text'], axis=1)
            else:
                ds['text'] = ds.apply(lambda x: x['formatted_search_name'] + f" ({x['text']} {name_status_map_c[x['status']]})" if x['status'] != 'accepted' else x['text'], axis=1)
            
            ds = ds.rename(columns={'taxon_id': 'id'})
            names = ds[['text','id']].to_json(orient='records')
    
    return HttpResponse(names, content_type='application/json')


def name_match(request):
    return render(request, 'taxa/name_match.html')


def taxon(request, taxon_id):
    stat_str, higherTaxa_str = '', ''
    refs, new_refs, experts, name_changes, taxon_history, name_history, links, per_usage_refs, taxon_views = [], [], [], [], [], [], [], [], []
    data = {}
    # 確認是否已刪除 & 如果是國外物種不顯示
    is_deleted = 0
    is_in_taiwan = 0
    not_official = 0
    has_taxon = False

    conn = pymysql.connect(**db_settings)

    query = """
                SELECT at.is_deleted, at.is_in_taiwan, at.not_official,
                    ac.cites_note, ac.iucn_note, ac.iucn_taxon_id, 
                    ac.red_note, ac.protected_note, tn.original_taxon_name_id, 
                    at.links, at.taieol_images as images, att.tree_stat, at.new_taxon_id
                FROM api_taxon at 
                LEFT JOIN api_taxon_tree att ON at.taxon_id = att.taxon_id
                LEFT JOIN api_conservation ac ON at.taxon_id = ac.taxon_id 
                JOIN taxon_names tn ON at.accepted_taxon_name_id = tn.id
                WHERE at.taxon_id = %s 
            """

    with conn.cursor() as cursor:
        cursor.execute(query, (taxon_id,))
        results = cursor.fetchone()
        if results:
            for i in range(len(cursor.description)):
                data[cursor.description[i][0]] = results[i]
            is_deleted = data['is_deleted']
            is_in_taiwan = data['is_in_taiwan']
            not_official = data['not_official']
            if not_official:
                data['not_official'] = gettext('未經正式記錄')
            has_taxon = True


    if has_taxon:

        # 取有效學名的那筆資料
        response = requests.get(f'{SOLR_PREFIX}taxa/select', params=[('fq', 'status:accepted'), ('fq', 'taxon_name_id:*'), ('q', f'taxon_id:{solr_quote(taxon_id)}')])
        solr_resp = response.json()
        solr_resp = solr_resp['response']['docs'][0]

        data['name'] = solr_resp.get('simple_name')
        sci_name = f"{solr_resp.get('formatted_accepted_name')} {solr_resp.get('name_author') if solr_resp.get('name_author') else ''}"
        data['sci_name'] = sci_name.strip()
        data['name_id'] = int(solr_resp.get('accepted_taxon_name_id').replace('.0',''))
        data['rank_id'] = int(solr_resp.get('taxon_rank_id').replace('.0',''))


        solr_get = ['common_name_c', 'alternative_name_c','lin_path', 'path','is_endemic', 'is_terrestrial', 'is_freshwater', 'is_brackish', 'is_marine', 'is_fossil', 'alien_type',
                    'cites', 'iucn', 'redlist', 'protected', 'is_cultured', 'alien_status_note']
        
        for ss in solr_get:
            data[ss] = solr_resp.get(ss)

        name_c_str = solr_resp.get('common_name_c')
        higherTaxa_str = solr_resp.get('simple_name')

        if solr_resp.get('alternative_name_c'):
            name_c_str += ',' + solr_resp.get('alternative_name_c')
            
        if name_c_str:
            higherTaxa_str += ' ' + name_c_str

        # 照片 用資料庫取得
        data['images'] = json.loads(data['images']) if data['images'] else []

        # 學名
        if data['rank_id'] == 47:
            # 不會超過上限 group concat維持
            query = """WITH view as (SELECT tnhp.taxon_name_id, CONCAT_WS(' ',an.formatted_name, an.name_author ) as sci_name 
                                    FROM taxon_name_hybrid_parent tnhp 
                                    JOIN api_names an ON tnhp.parent_taxon_name_id = an.taxon_name_id 
                                    WHERE tnhp.taxon_name_id = %s 
                                    ORDER BY tnhp.order) 
                        SELECT group_concat(sci_name SEPARATOR ' × ') FROM view 
                        GROUP BY taxon_name_id """
            with conn.cursor() as cursor:
                cursor.execute(query, (data['name_id'],))
                n = cursor.fetchone()
                if n:
                    data['sci_name'] = n[0] 


        # NOTE 這邊應該一定是accepted or deleted
        data['status'] = status_map_taxon_c['accepted']['en-us'] if get_language() == 'en-us' else f"{status_map_taxon_c['accepted']['zh-tw']} {status_map_taxon_c['accepted']['en-us']}"
        data['rank_d'] = rank_map[data['rank_id']]if get_language() == 'en-us' else f"{rank_map_c[data['rank_id']]} {rank_map[data['rank_id']]}"
        is_list = ['is_endemic','is_terrestrial','is_freshwater','is_brackish','is_marine','is_fossil']
        data['is_list'] = []
        for i in is_list:
            if data[i] == 1:
                data['is_list'].append(attr_map_c[i])
                if i in ['is_marine','is_brackish']:
                    links += [{'href': link_map['worms']['url_prefix'], 'title': link_map['worms']['title'], 'suffix': data['name'], 'category': link_map['worms']['category'], 'hidden_name': True}]
        if not is_in_taiwan:
            data['is_in_taiwan_text'] = gettext('不存在於臺灣')

        # 整理保育資訊
        data = create_conservation_note(data=data)

        # 高階層
        data['higher'] = []
        # 改為預設林奈階層
        if data['lin_path']:
            path = data['lin_path'].split('>')
            # 專家列表
            # 如果同一個專家有多個taxon_group要concat
            path = [p for p in path if p != taxon_id]
            if len(path):
                path_str = ' OR '.join(path)
                path_resp = requests.get(f'{SOLR_PREFIX}taxa/select?fq=is_deleted:false&fq=taxon_name_id:*&fq=status:accepted&q=taxon_id:({path_str})&fl=taxon_rank_id,taxon_id,formatted_accepted_name,common_name_c,alternative_name_c,simple_name&rows=1000')
                if path_resp.status_code == 200:
                    higher = pd.DataFrame(path_resp.json()['response']['docs'])
                    for cc in ['common_name_c','alternative_name_c','higherTaxa_str']:
                        if cc not in higher.keys():
                            higher[cc] = ''
                    higher['taxon_rank_id'] = higher['taxon_rank_id'].apply(lambda x: int(str(x).replace('.0','')) if x else '')
                    higher['rank_order'] = higher['taxon_rank_id'].apply(lambda x: rank_order_map[x])
                    higher = higher.replace({np.nan: '', None: ''})
                    for hi in higher.index:
                        higher_row = higher.iloc[hi]
                        name_c_str = higher_row.common_name_c
                        now_higherTaxa_str = higher_row.simple_name
                        if higher_row.alternative_name_c:
                            name_c_str += ',' + higher_row.alternative_name_c
                        if name_c_str:
                            now_higherTaxa_str += ' ' + name_c_str
                        higher.loc[hi, 'higherTaxa_str'] = now_higherTaxa_str
                    higher = higher.rename(columns={'formatted_accepted_name':'formatted_name','taxon_rank_id':'rank_id'})
                    # 補上階層未定 
                    # 先找出應該要有哪些林奈階層
                    current_rank_orders = higher.rank_order.to_list() + [rank_order_map[data['rank_id']]]
                    for x in lin_map.keys():
                        now_order = lin_map_w_order[x]['rank_order']
                        if now_order not in current_rank_orders and now_order < max(current_rank_orders) and now_order > min(current_rank_orders):
                            higher = pd.concat([higher, pd.Series({'rank_id': x, 'common_name_c': '地位未定', 'taxon_id': None, 'rank_order': lin_map_w_order[x]['rank_order']}).to_frame().T], ignore_index=True)
                    # 從最大的rank開始補
                    higher = higher.sort_values('rank_order', ignore_index=True, ascending=False)
                    for hi in higher[higher.taxon_id.isnull()].index:
                        found_hi = hi + 1
                        if found_hi < len(higher):
                            while not higher.loc[found_hi].taxon_id:
                                found_hi += 1
                        higher.loc[hi, 'formatted_name'] = f'{higher.loc[found_hi].formatted_name} {lin_map[higher.loc[hi].rank_id]} incertae sedis'
                    higher = higher.replace({None: '', np.nan: ''})
                    higher = higher.sort_values('rank_order', ignore_index=True)
                    for h in higher.index:
                        current_h_row = higher.loc[h]
                        current_h_dict = {}
                        if get_language() == 'en-us':
                            current_h_dict['a_content'] = f'{rank_map[current_h_row.rank_id]} {current_h_row.formatted_name}'
                        else:
                            current_h_dict['a_content'] = f'{current_h_row.formatted_name} {current_h_row.common_name_c}'
                        if current_h_row.taxon_id:
                            taxon_href = f'/{"en-us" if get_language() == "en-us" else "zh-hant"}/taxon/' + current_h_row.taxon_id
                            current_h_dict['a_href'] = taxon_href
                            current_h_dict['search_href'] = f'/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&higherTaxa={current_h_row.taxon_id}&higherTaxa_str={current_h_row.higherTaxa_str}'
                        else:
                            current_h_dict['a_href'] = None
                            current_h_dict['search_href'] = None
                        current_h_dict['rank_c'] = rank_map_c[current_h_row.rank_id]
                        if higher.loc[h].rank_id in lin_ranks: # 林奈階層
                            current_h_dict['rank_color'] = rank_color_map[current_h_row.rank_id]
                        else:
                            current_h_dict['rank_color'] = 'rank-second-gray'
                        data['higher'].append(current_h_dict)


        # 變更歷史 + 學名變遷
        query = """SELECT ath.type, ath.content, ac.short_author, DATE_FORMAT(ath.updated_at, "%%Y-%%m-%%d"), usr.name, ath.reference_id, ath.note, r.type, ath.is_deleted
                        FROM api_taxon_history ath 
                        LEFT JOIN users usr ON usr.id = ath.user_id
                        LEFT JOIN api_citations ac ON ac.reference_id = ath.reference_id
                        LEFT JOIN `references` r ON ath.reference_id = r.id
                        WHERE ath.taxon_id = %s ORDER BY ath.id DESC"""
        conn = pymysql.connect(**db_settings)
        with conn.cursor() as cursor:
            cursor.execute(query, (taxon_id, ))
            th = cursor.fetchall()
            taxon_history_df = pd.DataFrame(th, columns=['history_type', 'content', 'short_author', 'updated_at', 'editor', 'reference_id', 'note', 'reference_type','is_deleted'])
            name_history_list = taxon_history_df[taxon_history_df.history_type.isin([0,5])][['note','updated_at','reference_id','reference_type','history_type']].drop_duplicates().values

        # 取得names的時候要包含taxon_history裡面提到的name

        query = """ WITH base_name AS (
                        SELECT JSON_EXTRACT(note, "$.taxon_name_id") as taxon_name_id FROM api_taxon_history WHERE `type` IN (1,17) AND taxon_id = %s
                        UNION
                        SELECT JSON_EXTRACT(note, "$.old_taxon_name_id") as taxon_name_id FROM api_taxon_history WHERE `type` = 0 AND taxon_id = %s
                        UNION
                        SELECT JSON_EXTRACT(note, "$.new_taxon_name_id") as taxon_name_id FROM api_taxon_history WHERE `type` = 0 AND taxon_id = %s
                    )
                    SELECT atu.taxon_name_id, an.formatted_name, an.name_author, ac.short_author, atu.status,
                            ru.status, tn.nomenclature_id, tn.publish_year, ru.per_usages, ru.reference_id, 
                            tn.reference_id, r.publish_year, tn.rank_id, r.type, tn.original_taxon_name_id, ru.id,
                            'from_usages', tn.object_group, tn.autonym_group
                    FROM api_taxon_usages atu 
                    LEFT JOIN reference_usages ru ON atu.reference_id = ru.reference_id and atu.accepted_taxon_name_id = ru.accepted_taxon_name_id and atu.taxon_name_id = ru.taxon_name_id
                    LEFT JOIN api_names an ON an.taxon_name_id = atu.taxon_name_id
                    LEFT JOIN `references` r ON r.id = ru.reference_id
                    LEFT JOIN api_citations ac ON ac.reference_id = ru.reference_id
                    LEFT JOIN taxon_names tn ON tn.id = atu.taxon_name_id
                    WHERE atu.taxon_id = %s 
                    UNION 
                    SELECT tn.id, an.formatted_name, an.name_author, '', '', '', 
                           tn.nomenclature_id, tn.publish_year, '', NULL,
                           tn.reference_id, NULL, tn.rank_id, NULL, tn.original_taxon_name_id, NULL, 
                           'from_history', tn.object_group, tn.autonym_group
                    FROM taxon_names tn
                    LEFT JOIN api_names an ON an.taxon_name_id = tn.id
                    WHERE tn.id IN (SELECT taxon_name_id FROM base_name) 
                    """
        with conn.cursor() as cursor:
            cursor.execute(query, (taxon_id, taxon_id, taxon_id, taxon_id))
            names = cursor.fetchall()
            names = pd.DataFrame(names, columns=['taxon_name_id','sci_name','author','ref','taxon_status','ru_status',
                                                'nomenclature_id','publish_year','per_usages','reference_id', 
                                                'o_reference_id','r_publish_year','rank_id','r_type','original_taxon_name_id','ru_id',
                                                'name_source', 'object_group','autonym_group'])
            names = names.replace({np.nan: None})

            # author 學名作者
            # ref 學名使用文獻
            # publish_year 學名發表的文獻年份
            # r_publish_year 學名使用的文獻年份
            # reference_id 學名使用文獻id
            # o_reference_id 學名發表文獻id
            # r_publish_year 學名使用的文獻類別
            # taxon_status 學名在分類群的地位
            # ru_status 學名在學名使用的地位
            if len(names):
                names = names.sort_values('publish_year', ascending=False)
                names = names.replace({None:'',np.nan:''})
                # 如果是雜交組合 要根據parent補上作者資訊    
                # group concat 不會超過上限 維持原本寫法
                for tnid in names[(names.taxon_name_id!=data['name_id'])&(names.rank_id==47)].taxon_name_id:
                    query = """WITH view as (SELECT tnhp.taxon_name_id, CONCAT_WS(' ',an.formatted_name, an.name_author ) as sci_name 
                                FROM taxon_name_hybrid_parent tnhp 
                                JOIN api_names an ON tnhp.parent_taxon_name_id = an.taxon_name_id 
                                WHERE tnhp.taxon_name_id = %s 
                                ORDER BY tnhp.order) 
                                SELECT group_concat(sci_name SEPARATOR ' × ') FROM view 
                                GROUP BY taxon_name_id """
                    with conn.cursor() as cursor:
                        cursor.execute(query, (tnid,))
                        n = cursor.fetchone()
                        if n:
                            names.loc[names.taxon_name_id==tnid,'sci_name'] = n[0] 
                names['per_usages'] = names['per_usages'].apply(lambda x: json.loads(x) if x else [])
                # 給保育資訊note使用的學名連結
                names['sci_name_ori'] = names['sci_name']
                names['sci_name_ori'] = names.apply(lambda x: f'<a href="https://nametool.taicol.tw/{"en-us" if get_language() == "en-us" else "zh-tw"}/taxon-names/{int(x.taxon_name_id)}" target="_blank">{x.sci_name_ori}</a>', axis=1)
                # 為了學名排序
                names['sci_name_ori_1'] = names['sci_name'] 
                # 植物要補上學名發表年份
                names['author'] = names.apply(lambda x: f"{x.author}, {x.publish_year}" if x.nomenclature_id==2 and x.publish_year else x.author, axis=1)
                # 如果有author資訊 加上去
                names['sci_name'] = names.apply(lambda x: f'{x.sci_name} {x.author}' if x.author else x.sci_name, axis=1)
                # 加上學名連結
                names['sci_name'] = names.apply(lambda x: f'''<a href="https://nametool.taicol.tw/{"en-us" if get_language() == "en-us" else "zh-tw"}/taxon-names/{int(x.taxon_name_id)}" {'class="accpname"' if x.taxon_name_id == data['name_id'] else ''} target="_blank">{x.sci_name}</a>''', axis=1)
                # 如果per_usages中有其他ref則補上
                for pp in names['per_usages']:
                    for p in pp:
                        per_usage_refs.append(p.get('reference_id'))
                        # if p.get('reference_id') not in new_refs:
                        new_refs.append(p.get('reference_id'))
                # TODO 這邊縮排的順序可能會有問題 有一些沒有names的可能會跳過 造成沒有進入到這個區塊嗎 ? 還是一定會有names
                new_refs += names.reference_id.to_list()
                new_refs += names.o_reference_id.to_list()
                new_refs += [n[2] for n in name_history_list]
                new_refs = list(dict.fromkeys(new_refs))
                query = """(SELECT distinct(r.id), CONCAT_WS(' ' ,c.author, c.content), 
                            r.publish_year, c.author, c.short_author, r.type 
                            FROM api_citations c 
                            JOIN `references` r ON c.reference_id = r.id 
                            WHERE c.reference_id IN %s AND r.is_publish = 1 GROUP BY r.id 
                            UNION  
                            SELECT distinct(tn.reference_id), CONCAT_WS(' ' ,c.author, c.content), 
                            r.publish_year, c.author, c.short_author, r.type 
                            FROM taxon_names tn
                            JOIN api_citations c ON tn.reference_id = c.reference_id
                            JOIN `references` r ON c.reference_id = r.id
                            WHERE tn.id IN (SELECT DISTINCT(taxon_name_id) FROM api_taxon_usages WHERE taxon_id = %s))
                            ORDER BY author ASC, publish_year DESC """
                with conn.cursor() as cursor:
                    cursor.execute(query, (new_refs, taxon_id))
                    usage_refs = cursor.fetchall()
                    usage_refs = pd.DataFrame(usage_refs, columns=['reference_id','full_ref','publish_year','author','ref','r_type'])
                is_ambiguous_list = get_ambiguous_list(names=names)
                # 只整理目前usage的
                name_change_df = names[names.name_source=='from_usages'].reset_index(drop=True)
                for n in name_change_df.taxon_name_id.unique():
                    ref_list = []
                    ref_str = ''
                    # 如果是誤用名
                    if len(name_change_df[(name_change_df.taxon_name_id==n)&(name_change_df.taxon_status=='misapplied')]):
                        # 誤用學名使用的誤用文獻 (reference_usages資料表的per_usages裡的reference_id)
                        tmp_ref_list = []
                        for pu in name_change_df[(name_change_df.taxon_name_id==n)&(name_change_df.ru_status=='misapplied')].per_usages:
                            for ppu in pu:
                                current_ref = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'ref'].values[0]
                                current_year = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'publish_year'].values[0]
                                current_r_type = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'r_type'].values[0]
                                if ppu.get('pro_parte'):
                                    if current_ref:
                                        current_ref += f' ({gettext("部分")})'
                                # if current_ref not in ref_list: 
                                tmp_ref_list.append([current_ref,ppu.get('reference_id'),current_year,current_r_type,ppu.get('pro_parte')])
                        # 應該要最後再判斷有沒有pro parte才對? 不然重複出現的reference可能會漏掉pro parte
                        # 並且一起排除掉重複
                        if len(tmp_ref_list):
                            tmp_ref_df = pd.DataFrame(tmp_ref_list, columns=['ref','reference_id','year','r_type','pro_parte'])
                            tmp_ref_df = tmp_ref_df.sort_values(by='pro_parte', ascending=False)
                            tmp_ref_df = tmp_ref_df.drop_duplicates(subset='reference_id', keep='first')
                            ref_list = list(tmp_ref_df[['ref','reference_id','year','r_type']].values)
                        # 排除backbone
                        ref_list = [ r for r in ref_list if r[3] not in [4,6] ]
                        ref_list = pd.DataFrame(ref_list,columns=['ref','ref_id','year','r_type']).drop_duplicates().sort_values('year')
                        min_year = ref_list.year.min()
                        # 決定排序的publish_year
                        # ref_list = [f"<a href='https://nametool.taicol.tw/{'en-us' if get_language() == 'en-us' else 'zh-tw'}/references/{int(r[1]['ref_id'])}' target='_blank'>{r[1]['ref']}</a>" for r in ref_list.iterrows()]
                        ref_list = [r[1]['ref'] for r in ref_list.iterrows()]
                        ref_str = ('; ').join(ref_list)
                        if ref_str:
                            name_changes += [[f"{name_change_df[name_change_df.taxon_name_id==n]['sci_name'].values[0]} ({gettext('誤用')}): {ref_str}", min_year, name_change_df[name_change_df.taxon_name_id==n]['sci_name_ori_1'].values[0], False]]
                        else:
                            name_changes += [[name_change_df[name_change_df.taxon_name_id==n]['sci_name'].values[0] + f" ({gettext('誤用')})", '', name_change_df[name_change_df.taxon_name_id==n]['sci_name_ori_1'].values[0], False]]
                    else:
                        # 是否為動物法規的非原始組合名
                        is_iczn_not_original = True if len(name_change_df[(name_change_df.taxon_name_id==n)&(name_change_df.original_taxon_name_id!='')&(name_change_df.nomenclature_id==1)]) else False
                        # 先判斷是不是歧異
                        # 判斷本身是不是有效學名 如果是的話就不標歧異了
                        is_ambiguous = True if n in is_ambiguous_list and not len(names[(names.taxon_name_id==n)&(names.taxon_status=='accepted')])  else False
                        is_published_part = False
                        # 學名使用的相同引用文獻
                        for pu in name_change_df[(name_change_df.taxon_name_id==n)].per_usages:
                            tmp_ref_list = []
                            for ppu in pu:
                                if not is_iczn_not_original or (is_iczn_not_original and not ppu.get('is_from_published_ref', False)): # 排除學名本身發表文獻
                                    current_ref = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'ref'].values[0]
                                    current_year = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'publish_year'].values[0]
                                    current_r_type = usage_refs.loc[usage_refs.reference_id==ppu.get('reference_id'),'r_type'].values[0]
                                    if ppu.get('pro_parte'):
                                        if current_ref:
                                            current_ref += f' ({gettext("部分")})'
                                        if ppu.get('is_from_published_ref'):
                                            is_published_part = True
                                    tmp_ref_list.append([current_ref,ppu.get('reference_id'),current_year,current_r_type, ppu.get('pro_parte')])
                            # 應該要最後再判斷有沒有pro parte才對? 不然重複出現的reference可能會漏掉pro parte
                            # 並且一起排除掉重複
                            if len(tmp_ref_list):
                                tmp_ref_df = pd.DataFrame(tmp_ref_list, columns=['ref','reference_id','year','r_type','pro_parte'])
                                tmp_ref_df = tmp_ref_df.sort_values(by='pro_parte', ascending=False)
                                tmp_ref_df = tmp_ref_df.drop_duplicates(subset='reference_id', keep='first')
                                ref_list = list(tmp_ref_df[['ref','reference_id','year','r_type']].values)
                        # 有效學名使用的發表文獻
                        for r in name_change_df[(name_change_df.taxon_name_id==n)&(name_change_df.ru_status=='accepted')].index:
                            if name_change_df.loc[r].ref and name_change_df.loc[r].reference_id not in [rr[1] for rr in ref_list]:
                                ref_list.append([name_change_df.loc[r].ref, name_change_df.loc[r].reference_id, name_change_df.loc[r].r_publish_year, name_change_df.loc[r].r_type])
                        # 排除backbone & 自己的發表文獻
                        ref_list = [r for r in ref_list if r[3] not in [4,6] ]
                        # 如果不是動物的非原始組合名 排除自己的發表文獻 
                        if not is_iczn_not_original:
                            ref_list = [r for r in ref_list if r[1] not in name_change_df[name_change_df.taxon_name_id==n].o_reference_id.to_list()]
                        ref_list = pd.DataFrame(ref_list,columns=['ref','ref_id','year','r_type']).drop_duplicates().sort_values('year')
                        # 決定排序的publish_year
                        ref_list = [r[1]['ref'] for r in ref_list.iterrows()]
                        ref_str = ('; ').join(ref_list)
                        sep = ':' if is_iczn_not_original else ';'
                        # 202606修改: 如果此學名使用的per_usage文獻(3)=原始發表文獻(1)，且per_usages有pro parte，且部分&歧異同時存在 要標示部分
                        if is_published_part and is_ambiguous:
                            label = ' (' + gettext('部分') + ')'
                        elif is_ambiguous:
                            label = ' (' + gettext('歧異') + ')'
                        else:
                            label = ''
                        sci_name_str = name_change_df[name_change_df.taxon_name_id==n]['sci_name'].values[0]
                        if ref_str:
                            first_part = f"{sci_name_str}{label}{sep} {ref_str}"
                        else:
                            first_part = f"{sci_name_str}{label}"
                        name_changes += [[first_part,name_change_df[name_change_df.taxon_name_id==n]['publish_year'].min(), name_change_df[name_change_df.taxon_name_id==n]['sci_name_ori_1'].values[0], n == data['name_id']]]
                if name_changes:
                    name_changes = pd.DataFrame(name_changes, columns=['name_str','year','name','is_accepted'])
                    name_changes['name'] = name_changes['name'].str.replace('<i>','').str.replace('</i>','')
                    name_changes['year'] = name_changes.year.replace({'': None}) # 讓年份為空值的在最後面
                    # 有效名統一放在最下方，其餘依年份、學名排序
                    name_changes = name_changes.sort_values(by=['is_accepted','year','name'], ascending=[True, True, True], na_position='last')
                    name_changes = name_changes.name_str.to_list()


        # 文獻
        # 這邊改用 usage_refs 的資料
        # 1 學名本身的發表文獻(taxon_names資料表的reference_id) 要排除誤用
        # names.o_reference_id.to_list()
        # 2 有效學名使用的發布文獻(reference_usages資料表的reference_id)(可能會包含(1))
        # names[names.taxon_status=='accepted'].reference_id.to_list()
        # 3 學名使用的相同引用文獻(reference_usages資料表的per_usages裡的reference_id) (彙整不同篇文獻後，(3)可能會和(2)有重複)
        # 4 誤用學名使用的誤用文獻(reference_usages資料表的per_usages裡的reference_id)
        # per_usage_refs

        ref_id_list = []
        ref_id_list += list(names[names.taxon_status!='misapplied'].o_reference_id.unique()) # step 1
        ref_id_list += list(names[names.name_source=='from_usages'].reference_id.unique()) # step 2
        ref_id_list += list(per_usage_refs) # step 3 & 4
        # ref_id_list += list(names[names.taxon_status=='accepted'].reference_id.unique())

        if len(usage_refs):
            used_refs = [int(str(u).replace('.0','')) for u in ref_id_list if u]
            refs = usage_refs[(~usage_refs.r_type.isin([4,6]))&(usage_refs.reference_id.isin(used_refs))]

        # refs 文獻區塊

        # 取得expert
        if len(refs):
            query = "SELECT person_id FROM person_reference WHERE reference_id in %s"
            person_ids = []
            with conn.cursor() as cursor:
                cursor.execute(query, (list(refs.reference_id.unique()),))
                person_ids = cursor.fetchall()
                person_ids = [str(p[0]) for p in person_ids]
                person_ids = list(dict.fromkeys(person_ids))  # 去重、保序
                if len(person_ids):
                    url = f"{env('REACT_WEB_INTERNAL_API_URL')}/api/admin/expert/?person_id={(',').join(person_ids)}"
                    try:
                        person_resp = requests.get(url, timeout=3)
                        experts = person_resp.json().get('rows')
                    except requests.RequestException:
                        experts = []  # 撈不到就空的，頁面照常
            refs = list(refs.sort_values('publish_year')[['reference_id','full_ref']].drop_duplicates().values)


        data['alien_notes'] = []
        alien_notes = []
        has_cultured = 0

        # 這邊改成用solr已經存好的alien_note
        has_cultured, alien_notes = create_alien_type_display(alien_types=data['alien_status_note'])

        data['alien_notes'] = alien_notes
        if data['alien_type']:
            data['alien_type'] = attr_map_c[data['alien_type']]

        # 如果有is_cultured要加上去 如果是backbone不給文獻
        # 因為有些是下階層是栽培豢養才加上is_cultured 會沒有對應的cultured文獻

        # TODO 這邊是不是和create_alien_type_display裡面的重複了
        if not has_cultured and data['is_cultured']:
            data['alien_notes'].append({'alien_type': attr_map_c['cultured'],'note': None})

        name_history = create_name_history(names=names, name_history_list=name_history_list, ref_df=usage_refs)

        # 相關連結
        # ncbi如果超過一個就忽略

        links += create_link_display(data=data,taxon_id=taxon_id)

        taxon_history_df = taxon_history_df[taxon_history_df.is_deleted==0].reset_index(drop=True)
        taxon_history = create_history_display(taxon_history_df, get_language(), names)
        data['self'] = ''
        data['self'] = {'rank_color': rank_color_map[data['rank_id']] if data['rank_id'] in [3,12,18,22,26,30,34] else 'rank-second-gray',
                        'rank_c': rank_map_c[data['rank_id']],
                        'name_c': data['common_name_c']}

        # 子階層統計
        rank_map_dict = rank_map if get_language() == 'en-us' else rank_map_c
        # 種下
        infra_str = 'Infraspecies' if get_language() == 'en-us' else '種下'

        if stat_list := data.get('tree_stat'):
            # 包含栽培豢養 & 未經正式紀錄
            stat_list = json.loads(stat_list)
            stat_map_key = 'with_not_official_with_cultured'
            stats = []
            for sl in stat_list:
                stats.append({'rank_id': sl['rank_id'], 'count': sl['count'].get(stat_map_key) if sl['count'].get(stat_map_key) else 0})
            stats = pd.DataFrame(stats)
            spp = 0
            if len(stats):
                for sr in stats.rank_id.unique():
                    c = stats[stats.rank_id==sr]['count'].sum()
                    count_str = f'{rank_map_dict[sr]} {c}' if get_language() == 'en-us' else f'{c}{rank_map_dict[sr]}'
                    if sr <= 46 and sr >= 35:
                        spp += c
                    elif sr == 47:
                        if spp > 0:
                            infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                            stat_str += f"""<a href='/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&rank=35&rank=36&rank=37&rank=38&rank=39&rank=40&rank=41&rank=42&higherTaxa={taxon_id}&higherTaxa_str={higherTaxa_str}'>{infra_count_str} </a>"""
                        stat_str += f"""<a href='/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&rank={sr}&higherTaxa={taxon_id}&higherTaxa_str={higherTaxa_str}'>{count_str} </a>"""
                    else:
                        stat_str += f"""<a href='/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&rank={sr}&higherTaxa={taxon_id}&higherTaxa_str={higherTaxa_str}'>{count_str} </a>"""
                if spp > 0 and infra_str not in stat_str:
                    # 如果沒有47 最後要把種下加回去
                    infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                    stat_str += f"""<a href='/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&rank=35&rank=36&rank=37&rank=38&rank=39&rank=40&rank=41&rank=42&higherTaxa={taxon_id}&higherTaxa_str={higherTaxa_str}'>{infra_count_str}</a>"""
        
        if is_deleted:
            data['rank_d'] = 'Deleted' if get_language() == 'en-us' else '已刪除 Deleted'
            new_taxon_name = '', ''
            query = """SELECT tn.name, at.taxon_id FROM api_taxon at
                    JOIN taxon_names tn ON tn.id = at.accepted_taxon_name_id
                    WHERE at.taxon_id = %s
                    """
            with conn.cursor() as cursor:
                cursor.execute(query, (data['new_taxon_id'],))
                new_taxon_name = cursor.fetchone()
                if new_taxon_name:
                    new_taxon_name = new_taxon_name[0]
            data['is_deleted'] = True
            data['new_taxon_name'] = new_taxon_name

        taxon_views = create_view_display(taxon_id=taxon_id, accepted_taxon_name_id=data['name_id'], misapplied_names=list(name_change_df[name_change_df.taxon_status=='misapplied'].taxon_name_id.unique()))

    elif not has_taxon:
        taxon_id = None

    return render(request, 'taxa/taxon.html', {'taxon_id': taxon_id, 'data': data, 'links': links,
                                               'refs': refs, 'experts': experts, 'name_changes': name_changes,
                                               'taxon_history': taxon_history, 'stat_str': stat_str, 'name_history': name_history, 
                                               'taxon_views': taxon_views})


# 根據當下的條件判斷
def get_root_tree(request):
    translation.activate(request.POST.get('lang'))
    lin_rank = request.POST.get('lin_rank')
    with_cultured = request.POST.get('with_cultured')
    with_not_official = request.POST.get('with_not_official') # 未經正式紀錄 off: 排除, on: 包含


    if with_not_official == 'off' and with_cultured == 'off':
        stat_map_key = 'official_not_cultured'
    elif with_not_official == 'off' and with_cultured == 'on':
        stat_map_key = 'official_with_cultured'
    elif with_not_official == 'on' and with_cultured == 'off':
        stat_map_key = 'with_not_official_not_cultured'
    elif with_not_official == 'on' and with_cultured == 'on':
        stat_map_key = 'with_not_official_with_cultured'

    # if with_cultured != 'on': # 排除栽培豢養
    #     is_cultured = [0, None] 
    # else: # 包含栽培豢養
    #     is_cultured = [0,1]
        
    kingdom_dict = []
    infra_str = 'Infraspecies' if get_language() == 'en-us' else '種下'
    rank_map_dict = rank_map if get_language() == 'en-us' else rank_map_c

    conn = pymysql.connect(**db_settings)
    with conn.cursor() as cursor:
        query = """SELECT att.tree_stat, at.taxon_id FROM api_taxon_tree att 
                JOIN api_taxon at ON att.taxon_id = at.taxon_id
                WHERE at.rank_id = 3 OR at.rank_id = 50; """
        cursor.execute(query)
        stat_list = cursor.fetchall()
        conn.close()
        total_stats = []
        for sl in stat_list:
            if sl[0] and sl != '[]':
                sl_list = json.loads(sl[0])
                for ssl in sl_list:
                    total_stats.append({'rank_id': ssl['rank_id'], 'count': ssl['count'].get(stat_map_key) if ssl['count'].get(stat_map_key) else 0, 'kingdom_taxon': sl[1]})
        total_stats = pd.DataFrame(total_stats)
        if lin_rank == 'on':
            total_stats = total_stats[total_stats.rank_id.isin(lin_ranks+sub_lin_ranks)]

    for k in kingdom_taxon_map.keys():
        stats = total_stats[total_stats.kingdom_taxon==k]
        spp = 0
        stat_str = ''
        if len(stats):
            for sr in stats.rank_id.unique():
                c = stats[stats.rank_id==sr]['count'].sum()
                count_str = f'{rank_map_dict[sr]} {c}' if get_language() == 'en-us' else f'{c}{rank_map_dict[sr]}'
                if sr <= 46 and sr >= 35:
                    spp += c
                elif sr == 47:
                    if spp > 0:
                        infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                        stat_str += f"{infra_count_str} {count_str}"
                    else:
                        stat_str += f"{count_str} "
                else:
                    stat_str += f"{count_str} "
            if spp > 0 and infra_str not in stat_str:
                # 如果沒有47 最後要把種下加回去
                infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                stat_str += infra_count_str

        kingdom_dict.append({'taxon_id': k, 
                             'name': f"Kingdom {kingdom_taxon_map[k]['name']}" if get_language()=='en-us' else f"{kingdom_taxon_map[k]['common_name_c']} Kingdom {kingdom_taxon_map[k]['name']}",
                             'stat': stat_str.strip()})
    
    return JsonResponse(kingdom_dict, safe=False)

    # return render(request, 'taxa/taxon_tree.html', {'kingdom_dict':kingdom_dict, 'search_stat': search_stat, 'kingdom_dict_c': kingdom_dict_c})


def taxon_tree(request):
    # 預設包含栽培豢養&排除未經正式紀錄
    stat_map_key = 'official_with_cultured'

    # 第一層 kingdom
    kingdom_dict = []
    infra_str = 'Infraspecies' if get_language() == 'en-us' else '種下'
    rank_map_dict = rank_map if get_language() == 'en-us' else rank_map_c
    conn = pymysql.connect(**db_settings)
    with conn.cursor() as cursor:
        # 要加上病毒的unranked
        query = """SELECT att.tree_stat, at.taxon_id FROM api_taxon_tree att 
                JOIN api_taxon at ON att.taxon_id = at.taxon_id
                WHERE at.rank_id = 3 OR at.rank_id = 50; """
        cursor.execute(query)
        stat_list = cursor.fetchall()
        conn.close()
        total_stats = []
        for sl in stat_list:
            if sl[0] and sl != '[]':
                sl_list = json.loads(sl[0])
                for ssl in sl_list:
                    total_stats.append({'rank_id': ssl['rank_id'], 'count': ssl['count'].get(stat_map_key) if ssl['count'].get(stat_map_key) else 0, 'kingdom_taxon': sl[1]})
        total_stats = pd.DataFrame(total_stats)
        # 預設僅顯示林奈階層
        total_stats = total_stats[total_stats.rank_id.isin(lin_ranks+sub_lin_ranks)]

    for k in kingdom_taxon_map.keys():
        stats = total_stats[total_stats.kingdom_taxon==k]
        spp = 0
        stat_str = ''
        if len(stats):
            for sr in stats.rank_id.unique():
                c = stats[stats.rank_id==sr]['count'].sum()
                count_str = f'{rank_map_dict[sr]} {c}' if get_language() == 'en-us' else f'{c}{rank_map_dict[sr]}'
                if sr <= 46 and sr >= 35:
                    spp += c
                elif sr == 47:
                    if spp > 0:
                        infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                        stat_str += f"{infra_count_str} {count_str}"
                    else:
                        stat_str += f"{count_str} "
                else:
                    stat_str += f"{count_str} "
            if spp > 0 and infra_str not in stat_str:
                # 如果沒有47 最後要把種下加回去
                infra_count_str = f'{infra_str} {spp}' if get_language() == 'en-us' else f'{spp}{infra_str}'
                stat_str += infra_count_str
        
        kingdom_dict.append({'taxon_id': k, 
                             'name': f"{'Kingdom ' if kingdom_taxon_map[k]['name'] != 'Viruses' else ''}{kingdom_taxon_map[k]['name']}" if get_language()=='en-us' else f"{kingdom_taxon_map[k]['common_name_c']} {'Kingdom ' if kingdom_taxon_map[k]['name'] != 'Viruses' else ''}{kingdom_taxon_map[k]['name']}",
                             'stat': stat_str.strip()})
        
    # 要考慮是否已刪除or已被改為不存在於台灣
    s_taxon = list(SearchStat.objects.order_by('-count').values_list('taxon_id', flat=True)[:100])

    search_stat = []
    if s_taxon:
        # 原本用 ORDER BY FIELD(...) 動態產生佔位符，改為在 Python 依熱門順序排序後取前 6 筆
        query = """SELECT DISTINCT(at.taxon_id), acn.name_c as common_name, an.formatted_name
                    FROM api_taxon at
                    JOIN api_names an ON at.accepted_taxon_name_id = an.taxon_name_id
                    LEFT JOIN api_common_name acn ON acn.taxon_id = at.taxon_id AND acn.is_primary = 1
                    WHERE at.taxon_id IN %s AND at.is_in_taiwan = 1 AND at.is_deleted = 0;"""
        conn = pymysql.connect(**db_settings)
        with conn.cursor() as cursor:
            cursor.execute(query, (s_taxon,))
            tags = cursor.fetchall()
            conn.close()
            # 比對方式同 MySQL collation（不分大小寫、忽略尾端空白）
            norm = lambda x: str(x).rstrip().lower()
            order = {}
            for i, t in enumerate(s_taxon):
                order.setdefault(norm(t), i)
            tags = sorted(tags, key=lambda t: order.get(norm(t[0]), len(order)))[:6]
            for t in tags:
                if t[1] and get_language() == 'zh-hant':
                    search_stat.append({'taxon_id': t[0], 'name': t[1]})
                else:
                    search_stat.append({'taxon_id': t[0], 'name': t[2]})

    return render(request, 'taxa/taxon_tree.html', {'kingdom_dict':kingdom_dict, 'search_stat': search_stat})



def get_taxon_path(request):
    taxon_id = request.POST.get('taxon_id')
    lin_rank = request.POST.get('lin_rank')
    with_not_official = request.POST.get('with_not_official')
    with_cultured = request.POST.get('with_cultured')

    # 條件改用參數控制：1 = 不套用該條件, 0 = 套用
    include_not_official = 0 if with_not_official == 'off' else 1
    include_cultured = 1 if with_cultured == 'on' else 0 # 0: 排除栽培豢養

    resp = {}
    if taxon_id:
        conn = pymysql.connect(**db_settings)
        if lin_rank == 'on':
            query = "SELECT lin_path FROM api_taxon_tree WHERE taxon_id = %s;"
        else:
            query = "SELECT path FROM api_taxon_tree WHERE taxon_id = %s;"
        with conn.cursor() as cursor:
            cursor.execute(query, (taxon_id, ))
            ps = cursor.fetchone()
            conn.close()
            if ps:
                path = ps[0].split('>')
                query = """SELECT at.taxon_id, at.rank_id FROM api_taxon at
                            JOIN `ranks` r ON r.id = at.rank_id
                            WHERE at.taxon_id IN %s
                            AND (%s OR at.is_cultured != 1)
                            AND (%s OR at.not_official = 0)
                            ORDER BY r.order DESC;"""
                conn = pymysql.connect(**db_settings)
                with conn.cursor() as cursor:
                    cursor.execute(query, (path, include_cultured, include_not_official))
                    t_ids = cursor.fetchall()
                    conn.close()
                    resp['path'] = Reverse([t[0] for t in t_ids])
                    resp['rank_id'] = Reverse([t[1] for t in t_ids])
            else:
                resp['path'] = []
                resp['rank_id'] = []

    return HttpResponse(json.dumps(resp), content_type='application/json') 


# 參數順序：(parent taxon_id 清單, is_cultured 清單, include_not_official, show_name_c)
# include_not_official = 0 時套用 at.not_official = 0；show_name_c = 0 時不加中文名（CONCAT_WS 會略過 NULL）
SUB_TREE_SQL = """
                WITH base_query AS (
                    SELECT att.taxon_id, att.tree_stat,
                    att.parent_taxon_id as parent_taxon_id
                    FROM api_taxon_tree att
                    JOIN api_taxon at ON at.taxon_id = att.taxon_id
                    WHERE att.parent_taxon_id IN %s
                    AND at.is_in_taiwan = 1
                    AND at.is_deleted != 1 AND at.is_cultured IN %s
                    AND (%s OR at.not_official = 0)
                )
                SELECT
                    JSON_ARRAYAGG(
                        JSON_OBJECT(
                        'taxon_id', at.taxon_id,
                        'rank_id', at.rank_id,
                        'name_for_order', an.formatted_name,
                        'formatted_name', CONCAT_WS(' ', IF(%s, acn.name_c, NULL), r.display ->> '$."en-us"', an.formatted_name) ,
                        'rank', r.display ->> '$."zh-tw"',
                        'tree_stat', bq.tree_stat,
                        'rank_order', r.order
                        )
                    ), bq.parent_taxon_id
                FROM api_taxon at
                JOIN api_names an ON at.accepted_taxon_name_id = an.taxon_name_id
                JOIN base_query bq ON bq.taxon_id = at.taxon_id
                LEFT JOIN api_common_name acn ON acn.taxon_id = at.taxon_id AND acn.is_primary = 1
                JOIN ranks r ON at.rank_id = r.id
                GROUP BY bq.parent_taxon_id """

# 林奈階層版：parent 改用 lin_parent_taxon_id，並只取林奈階層
SUB_TREE_LIN_SQL = """
                WITH base_query AS (
                    SELECT att.taxon_id, att.tree_stat,
                    att.lin_parent_taxon_id as parent_taxon_id
                    FROM api_taxon_tree att
                    JOIN api_taxon at ON at.taxon_id = att.taxon_id
                    WHERE att.lin_parent_taxon_id IN %s
                    AND at.is_in_taiwan = 1
                    AND at.is_deleted != 1 AND at.is_cultured IN %s
                    AND (%s OR at.not_official = 0)
                    AND at.rank_id in (50,49,3,12,18,22,26,30,34,35,36,37,38,39,40,41,42,43,44,45,46)
                )
                SELECT
                    JSON_ARRAYAGG(
                        JSON_OBJECT(
                        'taxon_id', at.taxon_id,
                        'rank_id', at.rank_id,
                        'name_for_order', an.formatted_name,
                        'formatted_name', CONCAT_WS(' ', IF(%s, acn.name_c, NULL), r.display ->> '$."en-us"', an.formatted_name) ,
                        'rank', r.display ->> '$."zh-tw"',
                        'tree_stat', bq.tree_stat,
                        'rank_order', r.order
                        )
                    ), bq.parent_taxon_id
                FROM api_taxon at
                JOIN api_names an ON at.accepted_taxon_name_id = an.taxon_name_id
                JOIN base_query bq ON bq.taxon_id = at.taxon_id
                LEFT JOIN api_common_name acn ON acn.taxon_id = at.taxon_id AND acn.is_primary = 1
                JOIN ranks r ON at.rank_id = r.id
                GROUP BY bq.parent_taxon_id """


def get_sub_tree_list(request):

    sub_dict_list = []
    taxon_id = request.POST.getlist('taxon_id[]')
    rank_id = request.POST.getlist('rank_id[]')
    rank_id = [int(r) for r in rank_id]
    with_cultured = request.POST.get('with_cultured')
    lang = request.POST.get('lang', 'zh-hant')
    lin_rank = request.POST.get('lin_rank')
    with_not_official = request.POST.get('with_not_official')
    from_search_click = request.POST.get('from_search_click')

    # time_s = time.time()
    include_not_official = 0 if with_not_official == 'off' else 1  # 0: 排除未經正式紀錄
    show_name_c = 0 if lang == 'en-us' else 1  # 名稱前是否加中文名

    # cultured_condition = ''
    if with_cultured != 'on': # 排除栽培豢養
        is_cultured = [0, None] 
    else: # 包含栽培豢養
        is_cultured = [0,1]


    df = pd.DataFrame({'rank_id': rank_id, 'taxon_id': taxon_id})


    conn = pymysql.connect(**db_settings)

    # time_s = time.time()

    # 林奈階層 / 完整階層 使用不同的 parent 欄位，分成兩個固定 SQL（欄位名稱不能參數化）
    query = SUB_TREE_LIN_SQL if lin_rank == 'on' else SUB_TREE_SQL

    # print(query)
    with conn.cursor() as cursor:
        cursor.execute(query, (taxon_id, is_cultured, include_not_official, show_name_c))
        infos = cursor.fetchall()
        # print(infos)
        infos = pd.DataFrame(infos, columns=['info', 'taxon_id'])

    # print(df)
    # print(infos)
    for i in df.index:
        current_rank_order = rank_order_map[df.rank_id[i]]
        info_list = infos[infos.taxon_id==df.taxon_id[i]]['info'].to_list()
        sub_titles = []
        stat_list = []
        for info in info_list:
            infosss = json.loads(info)
            if len(infosss):
                # 考慮林奈階層
                infosss = pd.DataFrame(infosss).sort_values(['rank_order', 'name_for_order'], ascending=[False, True])
                if lin_rank == 'on':
                    infosss = infosss[infosss.rank_id.isin(lin_ranks+sub_lin_ranks)]
                infosss = infosss.to_dict('records')

                for ii in infosss:
                    # 在這步要排除掉比自己高階層的部分
                    if ii['rank_order'] > current_rank_order:
                        sub_titles.append([ii['taxon_id'], ii['rank_id'], ii['formatted_name'], ii['rank'], ii['rank_order']])
                        stat_list.append([ii['tree_stat'], ii['taxon_id']])
        # print(i)
        if x := get_tree_stat(taxon_id=df.taxon_id[i],
                                with_cultured=with_cultured,
                                rank_id=int(df.rank_id[i]),
                                from_search_click=from_search_click,
                                lang=lang,
                                with_not_official=with_not_official, 
                                conn=conn, 
                                stat_list=stat_list, 
                                sub_titles=sub_titles,
                                lin_rank=lin_rank):
            sub_dict_list.append(x)


    return HttpResponse(json.dumps(sub_dict_list), content_type='application/json') 


def Reverse(lst):
    new_lst = lst[::-1]
    return new_lst
 

def get_tree_stat(taxon_id,with_cultured,rank_id,from_search_click,lang,with_not_official,conn, stat_list,sub_titles,lin_rank):
    
    sub_dict = {}
    rank_id = int(rank_id)
    infra_str = 'Infraspecies' if lang == 'en-us' else '種下'
    rank_map_dict = rank_map if lang == 'en-us' else rank_map_c

    if with_not_official == 'off' and with_cultured == 'off':
        stat_map_key = 'official_not_cultured'
    elif with_not_official == 'off' and with_cultured == 'on':
        stat_map_key = 'official_with_cultured'
    elif with_not_official == 'on' and with_cultured == 'off':
        stat_map_key = 'with_not_official_not_cultured'
    elif with_not_official == 'on' and with_cultured == 'on':
        stat_map_key = 'with_not_official_with_cultured'

    # 如果有跳過的部分，要顯示地位未定
    # 先找出下一個林奈階層應該要是什麼
    next_lin_h = None
    if rank_id in lin_ranks:
        if lin_ranks.index(rank_id)+1 < len(lin_ranks):
            if lin_ranks[lin_ranks.index(rank_id)+1] < 34 or lin_ranks[lin_ranks.index(rank_id)+1] > 47:
                next_lin_h = lin_ranks[lin_ranks.index(rank_id)+1]

    uncertains = []
    uncertain_rank_order = []
    uncertain_rank = []
    if next_lin_h:
        next_lin_h_order = lin_map_w_order[next_lin_h]['rank_order']
        # 這邊要改用rank_order來判斷
        for st in sub_titles:
            # print(st)
            if not (st[1] == next_lin_h or st[-1] < next_lin_h_order):
                uncertains.append(st)
                if st[-1] not in uncertain_rank_order:
                    uncertain_rank_order.append(st[-1])
                    uncertain_rank.append(st[1])

    sub_stat = []
    for sl in stat_list:
        for ssl in sl[0]:
            sub_stat.append({'rank_id': ssl['rank_id'], 'count': ssl['count'].get(stat_map_key) if ssl['count'].get(stat_map_key) else 0, 'taxon_id': sl[1], 'rank_order':rank_order_map[ssl['rank_id']]})

    sub_stat = pd.DataFrame(sub_stat, columns=['count','rank_id','taxon_id','rank_order'])
    sub_stat = sub_stat.sort_values('rank_order')
    if lin_rank == 'on':
        sub_stat = sub_stat[sub_stat.rank_id.isin(lin_ranks+sub_lin_ranks)]
    sub_stat = sub_stat.reset_index(drop=True)


    for st in sub_titles:
        stat_str = ''
        spp = 0
        stat_name = ''
        rank_c = st[3]
        # 如果是自己種下的話 這邊要調整
        if st[1] in sub_lin_ranks:
            stats = sub_stat[(sub_stat.taxon_id==st[0])&(sub_stat.rank_id.isin(sub_lin_ranks))]
        else:
            stats = sub_stat[(sub_stat.taxon_id==st[0])&(sub_stat.rank_order>st[-1])]
        stats = stats.reset_index(drop=True)
        if st[1] in lin_ranks:
            rank_color = rank_color_map[st[1]]
        else:
            rank_color = 'rank-second-gray'
        stat_name = st[2]
        for i in stats.index:
            s = stats.iloc[i]
            if s['count'] > 0:
                r_id = s.rank_id
                count_str = f'{rank_map_dict[r_id]} {int(s["count"])}' if lang == 'en-us' else f'{int(s["count"])}{rank_map_dict[r_id]}'
                if r_id <= 46 and r_id >= 35:
                    spp += s['count']
                elif r_id == 47:
                    if spp > 0:
                        infra_count_str = f'{infra_str} {int(spp)}' if lang == 'en-us' else f'{int(spp)}{infra_str}'
                        stat_str += f"{infra_count_str} {count_str}"
                    else:
                        stat_str += f"{count_str} "
                else:
                    stat_str += f"{count_str} "
        if spp > 0 and infra_str not in stat_str:
            # 如果沒有47 最後要把種下加回去
            infra_count_str = f'{infra_str} {int(spp)}' if lang == 'en-us' else f'{int(spp)}{infra_str}'
            stat_str += infra_count_str
            # stat_str += f"{spp}種下"
        if rank_c not in sub_dict.keys():
            sub_dict[rank_c] = {}
            sub_dict[rank_c]['data'] = [{'taxon_id': st[0], 'rank_id':st[1], 'name': stat_name, 'stat':stat_str.strip()}]
            sub_dict[rank_c]['rank_color'] = rank_color
            sub_dict[rank_c]['taxon_id'] = taxon_id
        else:
            sub_dict[rank_c]['data'] += [{'taxon_id': st[0], 'rank_id':st[1], 'name': stat_name, 'stat':stat_str.strip()}]
            sub_dict[rank_c]['taxon_id'] = taxon_id


    lack_r = []
    if uncertains:

        # 當前的階層
        query = """SELECT an.formatted_name 
                    FROM api_taxon at
                    JOIN api_names an ON at.accepted_taxon_name_id = an.taxon_name_id 
                    WHERE at.taxon_id = %s"""
        with conn.cursor() as cursor:
            cursor.execute(query, (taxon_id,))
            taxon_info = cursor.fetchone()
            formatted_name = taxon_info[0]

        lack_r = [next_lin_h]
        for nlh in lack_r:
            stat_str = ''
            spp = 0
            stat_name = ''
            rank_color = rank_color_map[nlh]
            rank_c = rank_map_c[nlh]
            stats = sub_stat[sub_stat.taxon_id.isin([un[0] for un in uncertains])]
            stats = stats.groupby(['rank_order','rank_id'],as_index=False).sum('count')

            stats = stats[stats.rank_order > rank_order_map[nlh]]
            stats = stats.reset_index(drop=True)
            # 補所有地位未定的部分
            stat_name = f'{formatted_name} {lin_map[nlh]} incertae sedis' if lang == 'en-us' else f'地位未定 {formatted_name} {lin_map[nlh]} incertae sedis' 
            for i in stats.index:
                s = stats.iloc[i]
                if s['count'] > 0:
                    r_id = s.rank_id
                    count_str = f'{rank_map_dict[r_id]} {int(s["count"])}' if lang == 'en-us' else f'{int(s["count"])}{rank_map_dict[r_id]}'
                    if r_id <= 46 and r_id >= 35:
                        spp += s['count']
                    elif r_id == 47:
                        if spp > 0:
                            infra_count_str = f'{infra_str} {int(spp)}' if lang == 'en-us' else f'{int(spp)}{infra_str}'
                            stat_str += f"{infra_count_str} {count_str}"
                        else:
                            stat_str += f"{count_str} "
                    else:
                        stat_str += f"{count_str} "
            if spp > 0 and infra_str not in stat_str:
                # 如果沒有47 最後要把種下加回去
                infra_count_str = f'{infra_str} {int(spp)}' if lang == 'en-us' else f'{int(spp)}{infra_str}'
                stat_str += infra_count_str
            if rank_map_c[nlh] not in sub_dict.keys():
                sub_dict[rank_c] = {}
                sub_dict[rank_c]['data'] = [{'taxon_id': None, 'rank_id':nlh, 'name': stat_name, 'stat':stat_str.strip()}]
                sub_dict[rank_c]['rank_color'] = rank_color
                sub_dict[rank_c]['taxon_id'] = taxon_id
            else:
                sub_dict[rank_c]['data'] += [{'taxon_id': None, 'rank_id':nlh, 'name': stat_name, 'stat':stat_str.strip()}]
                sub_dict[rank_c]['taxon_id'] = taxon_id
    final_sub_dict = {}
    final_sub_dict['has_lack'] = False
    total_ranks = []
    for r in rank_map_c.keys():
        if sub_dict.get(rank_map_c[r]):
            total_ranks.append(r)
            final_sub_dict[rank_map_c[r]] = sub_dict[rank_map_c[r]]

    for r in lack_r:
        final_sub_dict[rank_map_c[r]]['parent_rank_id'] = total_ranks[total_ranks.index(r) - 1]

    # 把補了地位未定的階層拿掉
    if lack_r:
        final_sub_dict['has_lack'] = True
        for ur in uncertain_rank:
            if rank_map_c[ur] in final_sub_dict.keys():
                final_sub_dict.pop(rank_map_c[ur])

    return final_sub_dict




def update_search_stat(request):
    if taxon_id := request.POST.get('taxon_id'):
        if SearchStat.objects.filter(taxon_id=taxon_id).exists():
            ss = SearchStat.objects.filter(taxon_id=taxon_id).update(count=F('count')+1,updated_at=timezone.now())
        else:
            ss = SearchStat.objects.create(taxon_id=taxon_id,count=1)
    return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json') 


def get_match_result(request):

    translation.activate(request.POST.get('lang'))
    response = {}
    response['page'] = {}
    namecode_list = []
    best = request.POST.get('best','yes')
    name = request.POST.get('name')
    page = int(request.POST.get('page', 1))

    response['header'] = f'''<tr>
				<td>{gettext("查詢字串")}</td>
				<td>{gettext("比對結果")}</td>
				<td>{gettext("分數")}</td>
				<td>{gettext("地位")}</td>
				<td>{gettext("接受學名")}</td>
				<td>{gettext("中文名")}</td>
				<td>{gettext("界")}</td>
				<td>{gettext("所屬類群")}</td>
				<td>{gettext("階層")}</td>
				<td>{gettext("物種資訊")}</td>
				<td>{gettext("保育類")}</td>
				<td>{gettext("臺灣紅皮書")}</td>
				<td>{gettext("IUCN評估")}</td>
			</tr>'''

    # 用loop取得name match結果 每頁10筆
    if name:
        name = name.splitlines()
        name = [n.strip() for n in name if n]

        # 排除重複 & 空值
        name_list = []
        for n in name:
            if n not in name_list and n:
                name_list.append(n)

        response['page']['current_page'] = page
        response['page']['total_page'] = math.ceil(len(name_list) / 10)
        response['page']['page_list'] = get_page_list(response['page']['current_page'], response['page']['total_page'])
        name_list = name_list[(page-1)*10:page*10]

        names = ('|').join(name_list)
        url = env('NOMENMATCH_ROOT')

        query_dict =  {
            'names': names,
            'best': best,
            'format': 'json',
            'source': 'taicol'
        }

        if request.POST.get('is_in_taiwan') == 'true':
            query_dict['is_in_taiwan'] = True

        if request.POST.get('bio_group-select') != 'all':
            query_dict['bio_group'] = request.POST.get('bio_group-select')
        
        if kingdoms := request.POST.getlist('kingdom'):
            if 'all' not in kingdoms:
                query_dict['kingdom'] = ",".join([f'"{k}"' for k in kingdoms])

        
        if ranks := request.POST.getlist('rank'):
            query_dict['taxon_rank'] = ",".join([f'"{rank_map[int(r)]}"' for r in ranks])

        result = requests.post(url, data=query_dict)

        if result.status_code == 200:
            result = result.json()
            data = result['data']
            df_flat = pd.DataFrame()
            namecode_list = []
            for ddd in data:
                for dd in ddd:
                    tmp_dict = {
                        'search_term': dd['search_term'],
                        'matched_clean': dd['matched_clean'], 
                    }
                    for d in dd['results']:
                        tmp_dict.update(d)
                        namecode_list.append(d['namecode'])
                        df_flat = pd.concat([df_flat, pd.DataFrame([tmp_dict])], ignore_index=True)
                    if not dd['results']:
                        df_flat = pd.concat([df_flat, pd.DataFrame([{'search_term': dd['search_term'], 'namecode': 'no match', 'formatted_name': gettext('無結果')}])], ignore_index=True)
            df = df_flat
            # 確認是否有對到多個學名的情況
            matched_count = df[['search_term','namecode']].groupby('search_term', as_index=False).count()
            matched_count = matched_count.rename(columns={'namecode': 'taxon_id'})


            if namecode_list:
                solr_cols = ['is_in_taiwan', 'is_endemic', 'alien_type', 'taxon_id','protected_category', 'red_category', 'iucn_category', 'rank_id', 'formatted_name', 'common_name_c']
                taxon_ids_str = ' OR '.join(namecode_list)
                # 取有效學名的那筆資料
                resp = requests.get(f'{SOLR_PREFIX}taxa/select?fl=is_in_taiwan,is_endemic,alien_type,taxon_id,protected,redlist,iucn,taxon_rank_id,formatted_accepted_name,common_name_c,taxon_id&fq=status:accepted&fq=taxon_name_id:*&q=taxon_id:({taxon_ids_str})&rows=10000000')
                solr_resp = resp.json()
                solr_resp = solr_resp['response']['docs']
                info = pd.DataFrame(solr_resp)
                info = info.rename(columns={
                    'protected': 'protected_category',
                    'redlist': 'red_category',
                    'iucn': 'iucn_category',
                    'taxon_rank_id': 'rank_id',
                    'formatted_accepted_name': 'formatted_name',
                })
                for kk in solr_cols:
                    if kk not in info.keys():
                        info[kk] = None
                info = info[solr_cols]
                info['rank_id'] = info['rank_id'].apply(lambda x: int(x) if x else x)

                # 這邊的simple name是從nomen match來的 是比對到學名本身的simple name
                df = df[['search_term','simple_name','score','name_status','namecode','family','kingdom','phylum','class','order','genus']].merge(info,how='left',left_on='namecode',right_on='taxon_id')
                
                # 如果有多個結果 
                
                custom_dict = {'accepted': 0, 'not-accepted': 1, 'misapplied': 2}

                final_df = []

                # 改成和input names的順序相同
                for dd in name_list:
                # for dd in df.search_term.unique():
                    if matched_count[matched_count.search_term==dd].taxon_id.values[0] > 1:
                        if best == 'yes':
                            taxon_tmp = df[df.search_term==dd].sort_values(by=['name_status'], key=lambda x: x.map(custom_dict)).sort_values(by='is_in_taiwan',ascending=False)
                            taxon_tmp = taxon_tmp.replace({np.nan: '', None: ''})
                            now_record = taxon_tmp.to_dict('records')[0]
                            if len(taxon_tmp[(taxon_tmp.name_status==now_record.get('name_status'))&(taxon_tmp.is_in_taiwan==now_record.get('is_in_taiwan'))]) == 1:
                                # 地位不同 -> 依照優先序給
                                # 要標注有多個結果
                                final_df.append(now_record)
                            else:
                                # 全部地位相同 -> 不回傳 但提示有多個結果
                                final_df.append({'search_term': now_record.get('search_term')})
                        else:
                            # 排序 但全給
                            taxon_tmp = df[df.search_term==dd].sort_values(by=['name_status'], key=lambda x: x.map(custom_dict)).sort_values(by='is_in_taiwan',ascending=False).sort_values(by='score',ascending=False)
                            taxon_tmp = taxon_tmp.replace({np.nan: '', None: ''})
                            now_records = taxon_tmp.to_dict('records')
                            for now_record in now_records:
                                final_df.append(now_record)
                    else:
                        final_df.append(df[df.search_term==dd].to_dict('records')[0])


                df = pd.DataFrame(final_df, columns=['search_term', 'simple_name', 'score', 'name_status', 'namecode', 'family', 'kingdom',
                                                    'phylum', 'class', 'order', 'genus', 'is_in_taiwan', 'is_endemic',
                                                    'alien_type', 'taxon_id', 'protected_category', 'red_category',
                                                    'iucn_category', 'rank_id', 'formatted_name', 'common_name_c'])
                df['name_status'] = df['name_status'].replace({'accepted': gettext('有效'), 'not-accepted': gettext('無效'), 'misapplied': gettext('誤用')})
                df = df.replace({np.nan: '', None: ''})
                df.loc[(df.namecode=='no match'),'formatted_name']= gettext('無結果')

                # taxon group
                for i in df.index:
                    current_rank = df.iloc[i].rank_id
                    if current_rank:
                        if current_rank <= 3:
                            df.loc[i,'taxon_group'] = ''
                        elif current_rank < 30: # 屬以上取上層:
                            higher = [h for h in [3,12,18,22,26] if h < current_rank]
                            df.loc[i,'taxon_group'] = df.loc[i,rank_map[higher[-1]].lower()] 
                        else: #取科
                            df.loc[i,'taxon_group'] = df.loc[i,'family'] 
                    else:
                        df.loc[i,'taxon_group'] = ''
                    if df.iloc[i].alien_type:
                        if get_language() == 'en-us':
                            df.loc[i,'alien_type'] = attr_map[df.iloc[i].alien_type]
                        else:
                            df.loc[i,'alien_type'] = attr_map_c[df.iloc[i].alien_type]

                is_list = ['is_endemic']
                for ii in is_list:
                    if get_language() == 'en-us':
                        df[ii] = df[ii].apply(lambda x: attr_map[ii] if x == 1 else '')
                    else:
                        df[ii] = df[ii].apply(lambda x: attr_map_c[ii] if x == 1 else '')

                df['is_in_taiwan'] = df['is_in_taiwan'].apply(lambda x: gettext('不存在於臺灣') if x == 0 else '')


                df['rank'] = df['rank_id'].apply(lambda x: gettext(rank_map_c[x]) if x else '')


            response['matched_count'] = dict(matched_count.values.tolist())
                    
            df = df.replace({np.nan: '', None: ''})
            df = df.drop_duplicates()

            response['more_than_one_str'] = gettext('查詢字串有多個比對結果')

            response['data'] = json.loads(df.to_json(orient='records'))
            response['next'] = gettext('下一頁')
            response['prev'] = gettext('上一頁')
            

    return HttpResponse(json.dumps(response), content_type='application/json')


def download_match_results_offline(request):
    if error := check_offline_request(request):
        return error
    submit_offline(download_match_results, request)
    return JsonResponse({"status": 'success'}, safe=False)


# 統一改成離線產生
def download_match_results(request):

    # 下載的欄位
    cols = ["search_term","score","simple_name","matched_name_id","name_status","accepted_namecode","accepted_name","accepted_name_id","common_name_c",
            "kingdom","kingdom_c","phylum","phylum_c","class","class_c","order","order_c","family","family_c","genus","genus_c","rank",
            "is_endemic","alien_type","is_terrestrial","is_freshwater","is_brackish","is_marine","is_fossil","protected_category","red_category","iucn_category","cites_listing",
            "is_in_taiwan","not_official", "match_type"]
    

    best = request.POST.get('best','yes')
    name = request.POST.get('name')
    file_format = request.POST.get('file_format','csv')
    download_email = request.POST.get('download_email')
    final_df = pd.DataFrame()

    if name:
        # 去除空白
        name = name.splitlines()
        name = [n.strip() for n in name if n]
        all_name_list = []
        # 排除重複 & 空值
        for n in name:
            if n not in all_name_list:
                all_name_list.append(n)

        total_page = math.ceil(len(all_name_list) / 30)
        for page in range(total_page): 

            name_list = all_name_list[page*30:(page+1)*30]
            names = ('|').join(name_list)
            url = env('NOMENMATCH_ROOT')

            query_dict =  {
                'names': names,
                'best': best,
                'format': 'json',
                'source': 'taicol'
            }

            if request.POST.get('is_in_taiwan') == 'true':
                query_dict['is_in_taiwan'] = True

            if request.POST.get('bio_group-select') != 'all':
                # taxon_group是在NomenaMatch的欄位 -> 改為 bio_group
                query_dict['bio_group'] = request.POST.get('bio_group-select')
            
            if kingdoms := request.POST.getlist('kingdom'):
                if 'all' not in kingdoms:
                    query_dict['kingdom'] = ",".join([f'"{k}"' for k in kingdoms])

            
            if ranks := request.POST.getlist('rank'):
                query_dict['taxon_rank'] = ",".join([f'"{rank_map[int(r)]}"' for r in ranks])

            result = requests.post(url, data=query_dict)

            if result.status_code == 200:
                result = result.json()
                data = result['data']
                df_flat = pd.DataFrame()
                namecode_list = []
                for ddd in data:
                    for dd in ddd:
                        tmp_dict = {
                            'search_term': dd['search_term'],
                            'matched_clean': dd['matched_clean'], 
                        }
                        for d in dd['results']:
                            tmp_dict.update(d)
                            namecode_list.append(d['namecode'])
                            df_flat = pd.concat([df_flat, pd.DataFrame([tmp_dict])], ignore_index=True)
                        if not dd['results']:
                            df_flat = pd.concat([df_flat, pd.DataFrame([{'search_term': dd['search_term'], 'namecode': 'no match'}])], ignore_index=True)
                df = df_flat
                # 確認是否有對到多個學名的情況
                matched_count = df[['search_term','namecode']].groupby('search_term', as_index=False).count()
                matched_count = matched_count.rename(columns={'namecode': 'taxon_id'})

                #JOIN taxon
                if namecode_list:
                    solr_cols = ['is_in_taiwan', 'not_official', 'is_endemic', 'alien_type', 'is_terrestrial', 'is_freshwater', 'is_brackish', 'is_marine', 'is_fossil', 
                                 'taxon_id','protected_category', 'red_category', 'iucn_category', 'cites_listing', 'rank_id', 'formatted_name', 'common_name_c', 'accepted_name',
                                 'kingdom_c', 'phylum_c', 'class_c', 'order_c', 'family_c', 'genus_c']
                    taxon_ids_str = ' OR '.join(namecode_list)
                    # 取有效學名的那筆資料
                    resp = requests.get(f'{SOLR_PREFIX}taxa/select?fl=is_terrestrial,is_freshwater,is_brackish,is_marine,is_fossil,not_official,is_in_taiwan,is_endemic,alien_type,taxon_id,protected,redlist,iucn,cites,taxon_rank_id,formatted_accepted_name,common_name_c,kingdom_c,phylum_c,class_c,order_c,family_c,genus_c,taxon_id&fq=status:accepted&fq=taxon_name_id:*&q=taxon_id:({taxon_ids_str})&rows=10000000')
                    solr_resp = resp.json()
                    solr_resp = solr_resp['response']['docs']
                    info = pd.DataFrame(solr_resp)
                    info = info.rename(columns={
                        'protected': 'protected_category',
                        'redlist': 'red_category',
                        'iucn': 'iucn_category',
                        'cites': 'cites_listing',
                        'taxon_rank_id': 'rank_id',
                        'formatted_accepted_name': 'accepted_name',
                    })

                    info['accepted_name'] = info.accepted_name.str.replace('<i>','')
                    info['accepted_name'] = info.accepted_name.str.replace('</i>','')

                    for kk in solr_cols:
                        if kk not in info.keys():
                            info[kk] = None


                    info = info[solr_cols]
                    info['rank_id'] = info['rank_id'].apply(lambda x: int(x) if x else x)


                    df = df.merge(info,how='left',left_on='namecode', right_on='taxon_id')

                    # matched_name_id / accepted_name_id：與 nameMatch API 相同的取法
                    conn = pymysql.connect(**db_settings)
                    with conn.cursor() as cursor:
                        query = """SELECT DISTINCT t.name, t.id, t1.id, atu.taxon_id, atu.status
                                    FROM api_taxon_usages atu
                                    JOIN api_taxon at ON atu.taxon_id = at.taxon_id
                                    JOIN taxon_names t ON atu.taxon_name_id = t.id
                                    JOIN taxon_names t1 ON at.accepted_taxon_name_id = t1.id
                                    WHERE atu.taxon_id IN %s AND t.deleted_at IS NULL AND t1.deleted_at IS NULL"""
                        cursor.execute(query, (list(set(namecode_list)),))
                        name_ids = pd.DataFrame(cursor.fetchall(), columns=['simple_name', 'matched_name_id', 'accepted_name_id', 'namecode', 'name_status'])
                    conn.close()
                    name_ids = name_ids.drop_duplicates(subset=['simple_name', 'namecode', 'name_status'])
                    df = df.merge(name_ids, how='left', on=['simple_name', 'namecode', 'name_status'])
                    for c in ['matched_name_id', 'accepted_name_id']:
                        df[c] = df[c].apply(lambda x: str(int(x)) if pd.notnull(x) and x != '' else '')
                    # # 確認是否有對到多個學名的情況
                    # matched_count = df[['search_term','taxon_id']].groupby('search_term', as_index=False).count()
                    # 如果有多個結果 
                    custom_dict = {'accepted': 0, 'not-accepted': 1, 'misapplied': 2}
                    tmp_df = []
                    # for dd in df.search_term.unique():
                    for dd in name_list:
                        if matched_count[matched_count.search_term==dd].taxon_id.values[0] > 1:
                            if best == 'yes':
                                taxon_tmp = df[df.search_term==dd].sort_values(by=['name_status'], key=lambda x: x.map(custom_dict)).sort_values(by='is_in_taiwan',ascending=False)
                                taxon_tmp = taxon_tmp.replace({np.nan: '', None: ''})
                                now_record = taxon_tmp.to_dict('records')[0]
                                if len(taxon_tmp[(taxon_tmp.name_status==now_record.get('name_status'))&(taxon_tmp.is_in_taiwan==now_record.get('is_in_taiwan'))]) == 1:
                                    # 地位不同 -> 依照優先序給
                                    # 要標注有多個結果
                                    tmp_df.append(now_record)
                                else:
                                    # 全部地位相同 -> 不回傳 但提示有多個結果
                                    tmp_df.append({'search_term': now_record.get('search_term'), 'match_type': now_record.get('match_type')})
                            else:
                                # 排序 但全給
                                taxon_tmp = df[df.search_term==dd].sort_values(by=['name_status'], key=lambda x: x.map(custom_dict)).sort_values(by='is_in_taiwan',ascending=False).sort_values(by='score',ascending=False)
                                taxon_tmp = taxon_tmp.replace({np.nan: '', None: ''})
                                now_records = taxon_tmp.to_dict('records')
                                for now_record in now_records:
                                    tmp_df.append(now_record)
                        else:
                            tmp_df.append(df[df.search_term==dd].to_dict('records')[0])
                    df = pd.DataFrame(tmp_df)
                    df = df.replace({np.nan: '', None: ''})
                    df.loc[(df.namecode=='no match'),'match_type']= 'No match'
                    df['cites_listing'] = df['cites_listing'].apply(lambda x: x.replace('1','I').replace('2','II').replace('3','III'))
                    df['rank'] = df['rank_id'].apply(lambda x: rank_map[x] if x else '')
                    df.loc[df.taxon_id!='','is_endemic'] = df.loc[df.taxon_id.notnull(),'is_endemic'].apply(lambda x: 1 if x == 1 else 0)
                df = df.replace({np.nan: '', None: '', 'no match': ''})
                final_df = pd.concat([final_df,df],ignore_index=True)


    for c in cols:
        if c not in final_df.keys():
            final_df[c] = ''
    
    final_df = final_df[[c for c in cols if c in final_df.keys()]]

    final_df = final_df.rename(columns={"protected_category": "protected", "red_category": "redlist", "iucn_category": "iucn",
                                        "cites_listing": "cites", "accepted_namecode": "taxon_id", "name_status": "usage_status", "simple_name": "match_name"})
   
    final_df = final_df.drop_duplicates()


    now = datetime.datetime.now()+datetime.timedelta(hours=8)
    is_list = ["is_endemic","is_terrestrial","is_freshwater","is_brackish","is_marine","is_fossil","is_in_taiwan",'not_official']

    if file_format == 'json':
        # 改成True False                
        final_df[is_list] = final_df[is_list].replace({0: False, 1: True, '0': False, '1': True})
        df_file_name = f'taicol_download_{now.strftime("%Y%m%d%H%M%s")}.json'
        compression_options = dict(method='zip', archive_name=df_file_name)
        zip_file_name = df_file_name.replace(".json", f"_{uuid.uuid4().hex}.zip")  # 加隨機碼：避免同秒覆蓋、檔名被猜到
        final_df.to_json(f'/tc-web-volumes/media/match_result/{zip_file_name}', orient='records', compression=compression_options)
    else:
        # 改成字串true false
        final_df[is_list] = final_df[is_list].replace({0: 'false', 1: 'true', '0': 'false', '1': 'true'})
        df_file_name = f'taicol_download_{now.strftime("%Y%m%d%H%M%s")}.csv'
        compression_options = dict(method='zip', archive_name=df_file_name)
        zip_file_name = df_file_name.replace(".csv", f"_{uuid.uuid4().hex}.zip")  # 加隨機碼：避免同秒覆蓋、檔名被猜到
        final_df.to_csv(f'/tc-web-volumes/media/match_result/{zip_file_name}', compression=compression_options, index=False, escapechar='\\')

    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'
    download_url = scheme + "://" + request.META['HTTP_HOST']+ MEDIA_URL + os.path.join('match_result', zip_file_name)

    email_body = render_to_string('taxa/download.html', {'download_url': download_url, })
    send_mail('[TaiCOL] 下載比對結果', email_body, 'no-reply@taicol.tw', [download_email])



# 轉發給後台 API 的欄位白名單（對應 taxon.html #errorForm / register_taxon.html #registerTaxonForm）
FEEDBACK_FIELDS = ['title', 'feedback_type', 'taxon_id', 'description', 'reference', 'notify', 'name', 'email']
REGISTER_TAXON_FIELDS = ['register_type', 'bio_group', 'description', 'reference', 'notify', 'name', 'email']


def send_feedback(request):

    # Honeypot：bot 通常會填這個隱藏欄位
    if request.POST.get('web_url'):
        # 假裝成功，bot 收到 fail 會 retry
        return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json')

    # Turnstile 驗證
    if not verify_turnstile(request.POST.get('cf-turnstile-response')):
        return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json')

    req = request.POST
    date_str = timezone.now()+datetime.timedelta(hours=8)
    date_str = date_str.strftime('%Y/%m/%d')
    # 使用者輸入要放進 HTML 回覆範本，先跳脫避免 HTML injection
    name = html.escape(req.get('name') or '')
    description = html.escape(req.get('description') or '')
    taxon_id = html.escape(req.get('taxon_id') or '')

    # 只轉發表單上的欄位給後台 API，避免使用者自行加欄位（mass assignment）
    req = {k: req.getlist(k) for k in FEEDBACK_FIELDS if k in req}
    req['is_solved'] = ['0']

    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'

    url = f"{env('REACT_WEB_INTERNAL_API_URL')}/api/admin/feedback/save/"
    req['response'] = f"""
    
        <p>{name} 先生/小姐您好，</p>
        <br>
        <p>收到您 {date_str} 於TaiCOL針對物種編號 <a href="{scheme}://{request.META["HTTP_HOST"]}/taxon/{taxon_id}">{taxon_id}</a> 的留言：</p>
        <p>『{description}』</p>
        <br>
        <p>回覆如下：</p>
        <br>
        
        <br>
        敬祝   順心<br>
        <br>
        臺灣物種名錄<br>
        臺灣生物多樣性資訊機構<br>
        中央研究院生物多樣性研究中心<br>
        <br>
        TaiCOL<br>
        Taiwan Biodiversity Information Facility | TaiBIF<br>
        Biodiversity Research Centre, Academia Sinica<br>
    """
    resp = requests.post(url, data=req)
    if resp.status_code == 200:

        email_body = f'您好\n  \n 網站有新的錯誤回報\n  \n 請至管理後台查看： {env("REACT_WEB_API_URL")}/admin/feedback/'
        trigger_send_mail(email_body)

        return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json') 
    else:
        return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json') 


register_type_map = {
    1: '新種',
    2: '分類訂正',
    3: '漏登物種',
    4: '補充資料',

}

def send_register_taxon(request):

    # Honeypot：bot 通常會填這個隱藏欄位
    if request.POST.get('web_url'):
        # 假裝成功，bot 收到 fail 會 retry
        return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json')

    # Turnstile 驗證
    if not verify_turnstile(request.POST.get('cf-turnstile-response')):
        return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json')

    req = request.POST
    date_str = timezone.now()+datetime.timedelta(hours=8)
    date_str = date_str.strftime('%Y/%m/%d')
    # 使用者輸入要放進 HTML 回覆範本，先跳脫避免 HTML injection
    name = html.escape(req.get('name') or '')
    register_type = req.get('register_type')
    bio_group = html.escape(req.get('bio_group') or '')
    description = html.escape(req.get('description') or '')

    # 只轉發表單上的欄位給後台 API，避免使用者自行加欄位（mass assignment）
    req = {k: req.getlist(k) for k in REGISTER_TAXON_FIELDS if k in req}
    req['is_solved'] = ['0']

    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'

    url = f"{env('REACT_WEB_INTERNAL_API_URL')}/api/admin/register_taxon/save/"

    req['response'] = f"""
    
        <p>{name} 先生/小姐您好，</p>
        <br>
        <p>收到您 {date_str} 於TaiCOL登錄 {register_type_map[int(register_type)]} {bio_group}：</p>
        <br>
        <p>「{description}」</p>
        <br>
        <p>回覆如下：</p>
        <br>
        
        <br>
        敬祝   順心<br>
        <br>
        臺灣物種名錄<br>
        臺灣生物多樣性資訊機構<br>
        中央研究院生物多樣性研究中心<br>
        <br>
        TaiCOL<br>
        Taiwan Biodiversity Information Facility | TaiBIF<br>
        Biodiversity Research Centre, Academia Sinica<br>
    """

    resp = requests.post(url, data=req)
    if resp.status_code == 200:

        email_body = f'您好\n  \n 網站有新的登錄物種\n  \n 請至管理後台查看： {env("REACT_WEB_API_URL")}/admin/register_taxon/'
        trigger_send_mail(email_body)

        return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json') 
    else:
        return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json') 


def trigger_send_mail(email_body):
    task = threading.Thread(target=bk_send_mail, args=(email_body,))
    task.start()
    return JsonResponse({"status": 'success'}, safe=False)


def bk_send_mail(email_body):
    send_mail('[TaiCOL] 網站錯誤回報', email_body, 'no-reply@taicol.tw', ['catalogueoflife.taiwan@gmail.com'])




def trigger_send_register_mail(email_body):
    task = threading.Thread(target=bk_send_register_mail, args=(email_body,))
    task.start()
    return JsonResponse({"status": 'success'}, safe=False)


def bk_send_register_mail(email_body):
    send_mail('[TaiCOL] 登錄物種', email_body, 'no-reply@taicol.tw', ['catalogueoflife.taiwan@gmail.com'])


def get_solr_data_search(query_list, offset, response, limit, is_chinese, boost_query='*:*', sort=SEARCH_SORT):

    response['data'] = []
    response['facet'] = {}
    count = 0

    if is_chinese:

        # 同一個 taxon 可能有多個中文名符合 -> 用 collapse 每個 taxon 只留分數最高的一筆
        query = { "query": boost_query,
                  "offset": offset,
                  "limit": limit,
                  "fields": "taxon_id",
                  "filter": query_list + [COLLAPSE_TAXON],
                  "sort": sort,
                  "facet": search_facet
                }

        query_req = json.dumps(query)

        resp = requests.post(f'{SOLR_PREFIX}taxa/select?', data=query_req, headers={'content-type': "application/json" })
        resp = resp.json()

        response = create_facet_data(resp, response, is_chinese)

        # collapse 後 numFound 即為 taxon 數量
        count = resp['response']['numFound']

        if count:

            # 依排序後的 taxon_id 再 query 主要中文名那筆資料
            taxon_ids = [t.get('taxon_id') for t in resp['response']['docs']]

            query = { "query": "*:*",
                      "filter": [f"taxon_id: ({' OR '.join(taxon_ids)})","is_primary_common_name:true"],
                      "limit": limit,
                    }

            query_req = json.dumps(query)

            resp = requests.post(f'{SOLR_PREFIX}taxa/select?', data=query_req, headers={'content-type': "application/json" })
            resp = resp.json()

            # 依第一次 query 的順序重新排列
            order = {t: i for i, t in enumerate(taxon_ids)}
            resp['response']['docs'] = sorted(resp['response']['docs'], key=lambda d: order.get(d.get('taxon_id'), len(order)))

    else:

        query = { "query": boost_query,
          "offset": offset,
          "limit": limit,
          "filter": query_list,
          "sort": sort,
          "facet": search_facet
        }

        query_req = json.dumps(query)

        resp = requests.post(f'{SOLR_PREFIX}taxa/select?', data=query_req, headers={'content-type': "application/json" })
        resp = resp.json()

        count = resp['response']['numFound']
        response = create_facet_data(resp, response, is_chinese)

    if count:

        results = pd.DataFrame(resp['response']['docs'])
        results = results.rename(columns={'common_name': 'common_name_c', 'rank_id': 'rank'})

        # 一定要有的欄位
        musthave_cols = ['formatted_search_name','taxon_name_id','formatted_accepted_name','name_author','search_name_author','common_name_c','rank','status',
                        'kingdom', 'kingdom_c', 'taxon_group', 'taxon_group_c', 'is_endemic', 'alien_type']

        for m in musthave_cols:
            if m not in results.keys():
                results[m] = None

        results['name'] = results.apply(lambda x: x.formatted_search_name if x.taxon_name_id else x.formatted_accepted_name, axis=1)
        # 學名列顯示該學名本身的作者；中文名列顯示的是有效名，用有效名作者
        results['author'] = results.apply(lambda x: x.search_name_author if x.taxon_name_id else x.name_author, axis=1)

        results = results.replace({np.nan: None})

        if get_language() == 'en-us':
            results['rank'] = results['rank'].apply(lambda x: rank_map[int(x)])
            results['status'] = results['status'].apply(lambda x: x.capitalize() if x else None)
            results['alien_type'] = results['alien_type'].apply(lambda x: x.capitalize() if x else None)
        else:
            results['rank'] = results['rank'].apply(lambda x: rank_map_c[int(x)])
            results['status'] = results['status'].apply(lambda x: status_map_c[x] if x else None)
            results['kingdom'] = results.apply(lambda x: f"{x.kingdom_c} {x.kingdom}" if x.kingdom_c else x.kingdom, axis=1)
            results['taxon_group'] = results.apply(lambda x: f"{x.taxon_group_c} {x.taxon_group}" if x.taxon_group_c else x.taxon_group, axis=1)
            results['alien_type'] = results['alien_type'].apply(lambda x: attr_map_c[x] if x else None)

        results['is_endemic'] = results['is_endemic'].apply(lambda x: gettext('臺灣特有') if x == True else None)

        results = results.drop(columns=['path'],errors='ignore')
        results = results.replace({np.nan: '', None: ''})
        results = results.to_json(orient='records')
    
        response['data'] = json.loads(results)

    response['count'] = {}
    response['count']['total'] = [{'count': count}]
    # pagination
    response['page'] = {}
    response['page']['total_page'] = int(math.ceil((response['count']['total'][0]['count']) / limit))
    response['page']['current_page'] = int(offset / limit + 1)
    response['page']['page_list'] = get_page_list(response['page']['current_page'], response['page']['total_page'])

    response['kingdom_title'] = gettext('界')
    response['rank_title'] = gettext('階層')
    response['endemic_title'] = gettext('特有性')
    response['alien_type_title'] = gettext('原生/外來性')
    response['status_title'] = gettext('地位') 

    return response


def create_facet_data(resp, response, is_chinese):

    if 'kingdom' in resp['facets'].keys():
        kingdom = resp['facets']['kingdom']['buckets']
        kingdom = [k for k in kingdom if k['val']  in kingdom_map_c.keys()]
        if is_chinese:
            if get_language() == 'en-us':
                kingdom = [{'title': v['val'], 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in kingdom]
            else:
                kingdom = [{'title': kingdom_map_c[v['val']], 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in kingdom]
        else:
            if get_language() == 'en-us':
                kingdom = [{'title': v['val'], 'val': v['val'], 'count': v['count']} for v in kingdom]
            else:
                kingdom = [{'title': kingdom_map_c[v['val']], 'val': v['val'], 'count': v['count']} for v in kingdom]
        response['facet']['kingdom'] = kingdom

    if 'status' in resp['facets'].keys():
        status = resp['facets']['status']['buckets']
        if is_chinese:
            status = [{'title': gettext(status_map_c[v['val']]), 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in status]
        else:
            status = [{'title': gettext(status_map_c[v['val']]), 'val': v['val'], 'count': v['count']} for v in status]
        response['facet']['status'] = status


    if 'rank_id' in resp['facets'].keys():
        rank_id = resp['facets']['rank_id']['buckets']
        rank_id = sorted(rank_id, key=lambda x: rank_order_map.get(int(x["val"]), float("inf")))
        if is_chinese:
            if get_language() == 'en-us':
                rank_id = [{'title': gettext(rank_map[int(v['val'])]), 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in rank_id]
            else:
                rank_id = [{'title': gettext(rank_map_c[int(v['val'])]), 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in rank_id]
        else:
            if get_language() == 'en-us':
                rank_id = [{'title': gettext(rank_map[int(v['val'])]), 'val': v['val'], 'count': v['count']} for v in rank_id]
            else:
                rank_id = [{'title': gettext(rank_map_c[int(v['val'])]), 'val': v['val'], 'count': v['count']} for v in rank_id]
        response['facet']['rank'] = rank_id

    if 'is_endemic' in resp['facets'].keys():
        is_endemic = resp['facets']['is_endemic']['buckets']
        if is_chinese:
            is_endemic = [{'title': gettext('臺灣特有'), 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in is_endemic if v['val'] == True ]
        else:
            is_endemic = [{'title': gettext('臺灣特有'), 'val': v['val'], 'count': v['count']} for v in is_endemic if v['val'] == True ]
        response['facet']['is_endemic'] = is_endemic

    if 'alien_type' in resp['facets'].keys():
        alien_type = resp['facets']['alien_type']['buckets']
        if is_chinese:
            alien_type = [{'title': gettext(attr_map_c[v['val']]), 'val': v['val'], 'count': v['taxon_id']['numBuckets']} for v in alien_type]
        else:
            alien_type = [{'title': gettext(attr_map_c[v['val']]), 'val': v['val'], 'count': v['count']} for v in alien_type]
        response['facet']['alien_type'] = alien_type

    return response

def catalogue_search(request):
    response = {}
    keyword = request.GET.get('keyword', '').strip()
    limit = 20

    response = {'count': {'total':[{'count':0}]},'page': {'total_page':0, 'page_list': []},'data':[]}

    if request.method == 'POST':
        req = request.POST

        # 先確認是不是taxonID 若是的話直接跳轉至物種頁

        if req.get('keyword'):
            taxon_resp = requests.get(f'{SOLR_PREFIX}taxa/select', params={'q': f"taxon_id:{solr_quote(req.get('keyword'))}"})
            taxon_resp = taxon_resp.json()
            if taxon_resp['response']['numFound']:
                return HttpResponse(json.dumps({'is_taxon_id': True, 'taxon_id': req.get('keyword')},cls=NpEncoder))

        offset = limit * (int(req.get('page',1))-1)

        solr_query_list, is_chinese, boost_query = get_conditioned_solr_search(req)
        response = get_solr_data_search(solr_query_list, offset, response, limit, is_chinese, boost_query, get_search_sort(req, is_chinese))

        response['header'] = f"""
            <tr>
                {sort_header_td(gettext('學名'), 'name', req)}
                {sort_header_td(gettext('中文名'), 'common_name', req)}
                {sort_header_td(gettext('地位'), 'status', req)}
                <td>{gettext('原生/外來/特有性')}</td>
                {sort_header_td(gettext('階層'), 'rank', req)}
                {sort_header_td(gettext('所屬類群'), 'taxon_group', req)}
                {sort_header_td(gettext('界'), 'kingdom', req)}
            </tr>
            """
        
        response['next'] = gettext('下一頁')
        response['prev'] = gettext('上一頁')

        return HttpResponse(json.dumps(response,cls=NpEncoder))

    # 0 不開 1 開一層 2 全開
    filter = request.GET.get('filter', 1)
    return render(request, 'taxa/catalogue.html', {'filter': filter, 'ranks': rank_map_c, 'keyword': keyword})


def get_conditioned_solr_search(req): 

    query_list = []

    # 如果有facet的話

    # facet 欄位只允許白名單（對應 search_facet），值用引號包起來
    facet_field_map = {'rank': 'rank_id', 'endemic': 'is_endemic',
                       'kingdom': 'kingdom', 'status': 'status', 'rank_id': 'rank_id',
                       'is_endemic': 'is_endemic', 'alien_type': 'alien_type'}
    if (facet := facet_field_map.get(req.get('facet'))) and req.get('facet_value'):
        query_list.append(f"{facet}:{solr_quote(req.get('facet_value'))}")

    # NOTE 這邊是一定要加的 在網站的查詢一律只回傳 is_in_taiwan=1  的資料
    query_list.append('is_in_taiwan:true')
    query_list.append('is_deleted:false')

    # 如果有輸入keyword的話preselect 但是limit offset要加在preselect這邊
    # /.* .*/

    is_chinese = False
    boost_query = '*:*'

    if keyword := req.get('keyword','').strip():

        if re.search(r'[\u4e00-\u9fff]+', keyword):
            is_chinese = True

        keyword = unicode_to_plain(keyword)

        # 學名＋作者欄位（search_name_with_author 等）在索引時已去重音，關鍵字也用同樣方式處理
        # 只用在非中文查詢（NFKD 會改到部分中文字）
        if not is_chinese:
            keyword_plain = normalize_search_text(keyword)
            keyword_plain_reg_ = case_insensitive_regex(escape_solr_query(keyword_plain))
            keyword_plain_wo_rank_reg_ = case_insensitive_regex(escape_solr_query(remove_rank_char(keyword_plain)))

        keyword_wo_rank = remove_rank_char(keyword)
        keyword_wo_rank = escape_solr_query(keyword_wo_rank)
        keyword_wo_rank = process_text_variants(keyword_wo_rank)

        keyword = escape_solr_query(keyword)
        keyword = process_text_variants(keyword)



        keyword_reg_ = ''
        for j in keyword:
            keyword_reg_ += f"[{j.upper()}{j.lower()}]" if is_alpha(j) else j

        keyword_wo_rank_reg_ = ''
        for j in keyword_wo_rank:
            keyword_wo_rank_reg_ += f"[{j.upper()}{j.lower()}]" if is_alpha(j) else j



        keyword_type = req.get('name-select','equal')

        
        if is_chinese:
            if keyword_type == "equal":
                # 中文名可能有異體字 英文名有大小寫問題 要修改成REGEXP
                keyword_str = f"search_name:/{keyword}/ OR search_name_wo_rank:/{keyword_wo_rank}/ OR search_name:/{keyword_reg_}/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}/"
            elif keyword_type == "startwith":
                keyword_str = f"search_name:/{keyword}.*/ OR search_name_wo_rank:/{keyword_wo_rank}.*/ OR search_name:/{keyword_reg_}.*/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}.*/"
            else: # contain
                keyword_str = f"search_name:/.*{keyword}.*/ OR search_name_wo_rank:/.*{keyword_wo_rank}.*/ OR search_name:/.*{keyword_reg_}.*/ OR search_name_wo_rank:/.*{keyword_wo_rank_reg_}.*/"

            # 排序加權（常數分數）：完全相符 3 分 > 開頭相符 2 分 > 其他 1 分
            exact_q = f"search_name:/{keyword_reg_}/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}/"
            prefix_q = f"search_name:/{keyword_reg_}.*/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}.*/"
        else:
            # 學名：可只輸入學名，也可輸入「學名 + 作者」
            # 學名欄位與 with_author 欄位都要查：雜交公式名的 with_author 是「親本1 作者1 × 親本2 作者2」，
            # 作者夾在 × 前面，跨過 × 的關鍵字只能靠 search_name / search_name_wo_rank 比對
            name_exact = f"search_name:/{keyword_reg_}/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}/"
            name_prefix = f"search_name:/{keyword_reg_}.*/ OR search_name_wo_rank:/{keyword_wo_rank_reg_}.*/"
            author_exact = f"search_name_with_author:/{keyword_plain_reg_}/ OR search_name_wo_rank_with_author:/{keyword_plain_wo_rank_reg_}/"
            author_prefix = f"search_name_with_author:/{keyword_plain_reg_}.*/ OR search_name_wo_rank_with_author:/{keyword_plain_wo_rank_reg_}.*/"
            if keyword_type == "equal":
                keyword_str = f"{name_exact} OR {author_exact}"
            elif keyword_type == "startwith":
                keyword_str = f"{name_prefix} OR {author_prefix}"
            else: # contain
                keyword_str = (f"search_name:/.*{keyword_reg_}.*/ OR search_name_wo_rank:/.*{keyword_wo_rank_reg_}.*/ OR "
                               f"search_name_with_author:/.*{keyword_plain_reg_}.*/ OR search_name_wo_rank_with_author:/.*{keyword_plain_wo_rank_reg_}.*/")

            exact_q = f"{name_exact} OR {author_exact}"
            prefix_q = f"{name_prefix} OR {author_prefix}"

        query_list.append(keyword_str)

        boost_query = f"({exact_q})^=3 OR ({prefix_q})^=2 OR (*:*)^=1"

    # 如果沒有keyword的話 要排除掉搜尋中文名的資料 不然會有重複的問題

    if not is_chinese:
        query_list.append('taxon_name_id:*') # 確保不是中文名

    # 地位
    if status := req.getlist('status'):
        if len(status) < 3:
            ss_list = []
            for ss in status:
                ss_list.append(f'status:{solr_quote(ss)}')
            query_list.append(f"({' OR '.join(ss_list)})")

    # is_ 系列

    if req.get('is_endemic'):
        query_list.append('is_endemic:true')

    is_list = ['is_terrestrial','is_freshwater','is_brackish','is_marine']
    is_cond = []
    for i in is_list:
        if req.get(i):
            is_cond.append(f"{i}:true")

    if is_cond:
        query_list.append(f"({' OR '.join(is_cond)})")

    # fossil要獨立出來

    if req.get('is_fossil'):
        query_list.append('is_fossil:true')

    # rank

    rank = req.getlist('rank')
    if rank:
        rr_list = []
        for r in rank:
            rr_list.append(f'rank_id:{int(r)}')
        query_list.append(f"({' OR '.join(rr_list)})")


    # alien_type

    if alien_type := req.getlist('alien_type'):
        # c = 1
        aa_list = []
        for a in alien_type:
            aa_list.append(f'alien_type:{solr_quote(a)}')
        query_list.append(f"({' OR '.join(aa_list)})")


    # 日期
    # 不用考慮時差 已經是 UTC +8

    # 只接受 YYYY-MM-DD，其他格式原本就會讓 Solr 報錯
    if (date := req.get('date')) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
        date_type = req.get('date-select','gl')
        
        if date_type == "gl":
            date += 'T00:00:00Z'
            query_list.append(f'updated_at:[{date} TO *]')
        elif date_type == "sl":
            date += 'T23:59:59Z'
            query_list.append(f'updated_at:[* TO {date}]')
        else:
            query_list.append(f'updated_at:[{date}T00:00:00Z TO {date}T23:59:59Z]')

    # 保育資訊

    for con in ['protected','redlist','iucn']:
        if cs := req.getlist(con):
            cs_list = []
            for css in cs:
                if css == 'none':
                    cs_list.append(f'-{con}:*')
                else:
                    cs_list.append(f'{con}:{solr_quote(css)}')
            if cs_list:
                c_str = f"({' OR '.join(cs_list)})"
                query_list.append(c_str)

    # CITES類別要用like

    if cs := req.getlist('cites'):
        cs_list = []
        for css in cs:
            if css == 'none':
                cs_list.append(f'-cites:*')
            else:
                cs_list.append(f'cites:/.*{escape_solr_query(css)}.*/')
        if cs_list:
            c_str = f"({' OR '.join(cs_list)})"
            query_list.append(c_str)

    # 較高分類群

    if higher_taxon_ids := req.getlist('higherTaxa'):
        higher_list = []
        for h in higher_taxon_ids:
            higher_list.append(f'path:/.*{escape_solr_query(h)}.*/')

        query_list.append(f"({' OR '.join(higher_list)})")

    # 生物類群
    if bio_group := req.get('bio_group-select'):
        if bio_group in bio_group_map:
            bio_groups = bio_group_map[bio_group]

            if 'include' in bio_groups:
                includes = bio_groups['include']
                excludes = bio_groups.get('exclude', [])
            else:
                includes = bio_groups
                excludes = []

            include_q = ' OR '.join(f'path:/.*{b}.*/' for b in includes)
            query = f"({include_q})"

            if excludes:
                exclude_q = ' OR '.join(f'path:/.*{b}.*/' for b in excludes)
                query = f"({query} AND -({exclude_q}))"

            query_list.append(query)

    return query_list, is_chinese, boost_query


# 物種頁階層切換
def get_taxon_higher(request):

    final_path = []
    taxon_id = request.GET.get('taxon_id')
    selected_path = request.GET.get('path')
    # 欄位名稱無法參數化，只允許白名單
    if selected_path not in ('path', 'lin_path'):
        return HttpResponseBadRequest()
    rank_id = int(request.GET.get('rank_id'))
    path_str = ''

    conn = pymysql.connect(**db_settings)
    if selected_path == 'lin_path':
        query = "SELECT lin_path FROM api_taxon_tree WHERE taxon_id = %s"
    else:
        query = "SELECT path FROM api_taxon_tree WHERE taxon_id = %s"

    with conn.cursor() as cursor:
        cursor.execute(query, (taxon_id,))
        path_str = cursor.fetchone()

    # 改為預設林奈階層
    # higher = []
    if path_str:
        path = path_str[0].split('>')
        # print(path)
        # 專家列表
        # 如果同一個專家有多個taxon_group要concat
        path = [p for p in path if p != taxon_id]
        if len(path):
            path_str = ' OR '.join(path)
            path_resp = requests.get(f'{SOLR_PREFIX}taxa/select?fq=is_deleted:false&fq=taxon_name_id:*&fq=status:accepted&q=taxon_id:({path_str})&fl=taxon_rank_id,taxon_id,formatted_accepted_name,common_name_c,alternative_name_c,simple_name&rows=1000')
            if path_resp.status_code == 200:
                higher = pd.DataFrame(path_resp.json()['response']['docs'])
                # print(path_resp.json())
                for cc in ['common_name_c','alternative_name_c','higherTaxa_str']:
                    if cc not in higher.keys():
                        higher[cc] = ''
                higher['taxon_rank_id'] = higher['taxon_rank_id'].apply(lambda x: int(str(x).replace('.0','')) if x else '')
                higher['rank_order'] = higher['taxon_rank_id'].apply(lambda x: rank_order_map[x])
                higher = higher.replace({np.nan: '', None: ''})
                for hi in higher.index:
                    higher_row = higher.iloc[hi]
                    name_c_str = higher_row.common_name_c
                    now_higherTaxa_str = higher_row.simple_name
                    if higher_row.alternative_name_c:
                        name_c_str += ',' + higher_row.alternative_name_c
                    if name_c_str:
                        now_higherTaxa_str += ' ' + name_c_str
                    higher.loc[hi, 'higherTaxa_str'] = now_higherTaxa_str
                higher = higher.rename(columns={'formatted_accepted_name':'formatted_name','taxon_rank_id':'rank_id'})
                # 補上階層未定 
                # 先找出應該要有哪些林奈階層
                current_rank_orders = higher.rank_order.to_list() + [rank_order_map[rank_id]]
                for x in lin_map.keys():
                    now_order = lin_map_w_order[x]['rank_order']
                    if now_order not in current_rank_orders and now_order < max(current_rank_orders) and now_order > min(current_rank_orders):
                        higher = pd.concat([higher, pd.Series({'rank_id': x, 'common_name_c': '地位未定', 'taxon_id': None, 'rank_order': lin_map_w_order[x]['rank_order']}).to_frame().T], ignore_index=True)
                # 從最大的rank開始補
                higher = higher.sort_values('rank_order', ignore_index=True, ascending=False)
                for hi in higher[higher.taxon_id.isnull()].index:
                    found_hi = hi + 1
                    if found_hi < len(higher):
                        while not higher.loc[found_hi].taxon_id:
                            found_hi += 1
                    higher.loc[hi, 'formatted_name'] = f'{higher.loc[found_hi].formatted_name} {lin_map[higher.loc[hi].rank_id]} incertae sedis'
                higher = higher.replace({None: '', np.nan: ''})
                higher = higher.sort_values('rank_order', ignore_index=True)
                for h in higher.index:
                    current_h_row = higher.loc[h]
                    current_h_dict = {}
                    if get_language() == 'en-us':
                        current_h_dict['a_content'] = f'{rank_map[current_h_row.rank_id]} {current_h_row.formatted_name}'
                    else:
                        current_h_dict['a_content'] = f'{current_h_row.formatted_name} {current_h_row.common_name_c}'
                    if current_h_row.taxon_id:
                        taxon_href = f'/{"en-us" if get_language() == "en-us" else "zh-hant"}/taxon/' + current_h_row.taxon_id
                        current_h_dict['a_href'] = taxon_href
                        current_h_dict['search_href'] = f'/{"en-us" if get_language() == "en-us" else "zh-hant"}/catalogue?status=accepted&higherTaxa={current_h_row.taxon_id}&higherTaxa_str={current_h_row.higherTaxa_str}'
                    else:
                        current_h_dict['a_href'] = None
                        current_h_dict['search_href'] = None
                    current_h_dict['rank_c'] = rank_map_c[current_h_row.rank_id]
                    if higher.loc[h].rank_id in lin_ranks: # 林奈階層
                        current_h_dict['rank_color'] = rank_color_map[current_h_row.rank_id]
                    else:
                        current_h_dict['rank_color'] = 'rank-second-gray'
                    final_path.append(current_h_dict)


    return HttpResponse(json.dumps(final_path), content_type='application/json')


def register_taxon(request):
    return render(request, 'taxa/register_taxon.html')


# ========== 名錄產生器 ==========

CATALOGUE_TAXA_LIMIT = 1000  # 超過此 taxon 數改離線寄信


 
def _catalogue_response(df, opts, file_format, ts):
    if file_format == 'excel':
        buf = build_xlsx(df, opts)
        resp = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = f'attachment; filename=taicol_catalogue_{ts}.xlsx'
    else:
        buf = build_docx(df, opts)
        resp = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        resp['Content-Disposition'] = f'attachment; filename=taicol_catalogue_{ts}.docx'
    return resp
 
 
def generate_catalogue(request):
    """同步產生名錄（≤1000 taxa）。check_only=1 時只回傳 taxon 筆數。"""
    req = request.POST
    is_english = get_language() == 'en-us'
 
    solr_query_list, _, _ = get_conditioned_solr_search(req)
 
    # 只回傳筆數，供前端判斷 sync / offline
    if req.get('check_only'):
        return JsonResponse({'count': int(count_catalogue_taxa(solr_query_list)),
                             'limit': CATALOGUE_TAXA_LIMIT}, safe=False)
 
    file_format = req.get('file_format', 'word')  # word / excel
    opts = parse_options(req, is_english)
 
    df = get_catalogue_df(solr_query_list)
    if df.empty:
        return HttpResponse(status=204)
 
    now = datetime.datetime.now() + datetime.timedelta(hours=8)
    ts = now.strftime("%Y%m%d%H%M%S")
    return _catalogue_response(df, opts, file_format, ts)
 
 
def send_catalogue_request(request):
    """離線產生名錄（>1000 taxa），背景執行並寄信。"""
    if error := check_offline_request(request):
        return error
    is_english = get_language() == 'en-us'
    submit_offline(generate_catalogue_offline, request, is_english)
    return JsonResponse({"status": 'success'}, safe=False)
 
 
def generate_catalogue_offline(request, is_english):
    req = request.POST
    solr_query_list, _, _ = get_conditioned_solr_search(req)
 
    file_format = req.get('file_format', 'word')
    opts = parse_options(req, is_english)
    df = get_catalogue_df(solr_query_list)
 
    now = datetime.datetime.now() + datetime.timedelta(hours=8)
    ts = now.strftime("%Y%m%d%H%M%S")
    ext = 'xlsx' if file_format == 'excel' else 'docx'
 
    buf = build_xlsx(df, opts) if file_format == 'excel' else build_docx(df, opts)
 
    file_name = f'taicol_catalogue_{ts}_{uuid.uuid4().hex}.{ext}'  # 加隨機碼：避免同秒覆蓋、檔名被猜到
    out_dir = '/tc-web-volumes/media/catalogue'
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, file_name)
    with open(out_path, 'wb') as f:
        f.write(buf.getvalue())
 
    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'
    download_url = scheme + "://" + request.META['HTTP_HOST'] + MEDIA_URL + os.path.join('catalogue', file_name)
    email_body = render_to_string('taxa/download.html', {'download_url': download_url})
    send_mail('[TaiCOL] 名錄產生器', email_body, 'no-reply@taicol.tw', [req.get('download_email')])


# ========== 學名比對頁：名錄產生器（一律離線寄信） ==========

def send_match_catalogue_request(request):
    """比對結果 → 產物種名錄，背景執行並寄信。"""
    if error := check_offline_request(request):
        return error
    is_english = get_language() == 'en-us'
    submit_offline(generate_match_catalogue_offline, request, is_english)
    return JsonResponse({"status": 'success'}, safe=False)


def _collect_match_taxon_ids(request):
    """跑 NomenMatch，收集比對到的 namecode（= taxon_id），去重、去 no match。"""
    name = request.POST.get('name')
    best = request.POST.get('best', 'yes')
    if not name:
        return []

    names = [n.strip() for n in name.splitlines() if n.strip()]
    uniq = []
    for n in names:
        if n not in uniq:
            uniq.append(n)

    url = env('NOMENMATCH_ROOT')
    namecodes = []
    total_page = math.ceil(len(uniq) / 30)
    for page in range(total_page):
        chunk = uniq[page * 30:(page + 1) * 30]
        query_dict = {
            'names': '|'.join(chunk), 'best': best, 'format': 'json', 'source': 'taicol',
        }
        if request.POST.get('is_in_taiwan') == 'true':
            query_dict['is_in_taiwan'] = True
        if request.POST.get('bio_group-select') != 'all':
            query_dict['bio_group'] = request.POST.get('bio_group-select')
        if kingdoms := request.POST.getlist('kingdom'):
            if 'all' not in kingdoms:
                query_dict['kingdom'] = ",".join([f'"{k}"' for k in kingdoms])
        if ranks := request.POST.getlist('rank'):
            query_dict['taxon_rank'] = ",".join([f'"{rank_map[int(r)]}"' for r in ranks])

        result = requests.post(url, data=query_dict)
        if result.status_code == 200:
            for ddd in result.json()['data']:
                for dd in ddd:
                    for d in dd['results']:
                        nc = d.get('namecode')
                        if nc and nc != 'no match' and nc not in namecodes:
                            namecodes.append(nc)
    return namecodes


def generate_match_catalogue_offline(request, is_english):
    req = request.POST
    taxon_ids = _collect_match_taxon_ids(request)
    df = get_catalogue_df_by_taxon_ids(taxon_ids)

    file_format = req.get('file_format', 'word')
    opts = parse_options(req, is_english)

    now = datetime.datetime.now() + datetime.timedelta(hours=8)
    ts = now.strftime("%Y%m%d%H%M%S")
    ext = 'xlsx' if file_format == 'excel' else 'docx'

    buf = build_xlsx(df, opts) if file_format == 'excel' else build_docx(df, opts)

    file_name = f'taicol_catalogue_{ts}_{uuid.uuid4().hex}.{ext}'  # 加隨機碼：避免同秒覆蓋、檔名被猜到
    out_dir = '/tc-web-volumes/media/catalogue'
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, file_name), 'wb') as f:
        f.write(buf.getvalue())

    scheme = 'http' if env('WEB_ENV') == 'dev' else 'https'
    download_url = scheme + "://" + request.META['HTTP_HOST'] + MEDIA_URL + os.path.join('catalogue', file_name)
    email_body = render_to_string('taxa/download.html', {'download_url': download_url})
    send_mail('[TaiCOL] 名錄產生器', email_body, 'no-reply@taicol.tw', [req.get('download_email')])