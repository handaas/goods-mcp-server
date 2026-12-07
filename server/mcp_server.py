"""HandaaS 商品大数据 MCP 服务。"""

import json
import os
import sys
from hashlib import md5
from typing import Any, Literal
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
import threading
import time
from requests.adapters import HTTPAdapter


load_dotenv()

mcp = FastMCP(
    "零售商品动态",
    instructions=(
        "面向企业简称解析、商品发现、企业商品核验、海外店铺商品、品牌和渠道分析。"
        "组合场景通过 source、productType 或 view 选择一个上游数据源，"
        "单次工具调用不会默认触发多个计费接口。"
    ),
    dependencies=["python-dotenv", "requests"],
)

GATEWAY_BASE_URL = "https://console.handaas.com/api/v1/integrator/call_api"
DEFAULT_TIMEOUT_SECONDS = 30.0

PRODUCT_IDS = {
    "enterprise_search": "675cea1f0e009a9ea37edaa1",
    "retail_search": "6a609f509d30d4fcc00ccff5",
    "overseas_search": "66c9a954268e9d7292c1a9ab",
    "enterprise_retail_products": "6a62157cb050fd2d69e9f7ff",
    "enterprise_ecommerce_products": "66c33eff3c0917a9a02feb9d",
    "overseas_store_products": "66d5b7e0537c3f61d646c496",
    "brand_detail": "66c702b725f04ab44cd24d5e",
    "brand_product_overview": "66d5b7e1537c3f61d646c573",
    "domestic_store_channel": "66c702b725f04ab44cd24c83",
    "global_store_channel": "672b3125338beb3ec2f5dc43",
}

KeywordType = Literal["name", "nameId", "regNumber", "socialCreditCode"]
READ_ONLY_TOOL = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _request_timeout() -> float:
    """读取请求超时配置，非法值回退为默认值。"""
    raw_value = os.environ.get("HANDAAS_REQUEST_TIMEOUT", "")
    try:
        value = float(raw_value) if raw_value else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _credential(name: str) -> str | None:
    """读取并清理认证配置。"""
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("your_"):
        return None
    return value


def _build_signature(call_params: dict[str, str], secret_key: str) -> str:
    """按 HandaaS Integrator Gateway 规则生成 MD5 签名。"""
    plain_text = "".join(str(call_params[key]) for key in sorted(call_params))
    return md5(f"{plain_text}{secret_key}".encode("utf-8")).hexdigest()


def _compact_params(params: dict[str, Any]) -> dict[str, Any]:
    """移除未提供的可选参数，保留 0、False 和空字符串等有效值。"""
    return {key: value for key, value in params.items() if value is not None}


def _pagination_error(
    page_index: int,
    page_size: int,
    max_page_size: int = 50,
) -> dict[str, Any] | None:
    """校验 HandaaS 分页公共约束。"""
    if page_index < 1:
        return {"error": "pageIndex 必须大于等于 1", "parameter": "pageIndex"}
    if page_size < 1 or page_size > max_page_size:
        return {
            "error": f"pageSize 必须在 1 到 {max_page_size} 之间",
            "parameter": "pageSize",
        }
    return None


def _normalize_paged_result(result: Any) -> Any:
    """将上游翻页结果统一收口为 total 与 resultList。"""
    if not isinstance(result, dict) or "error" in result:
        return result
    result_list = result.get("resultList")
    if not isinstance(result_list, list):
        return result
    total = result.get("total", result.get("dataTotal", len(result_list)))
    return {"total": total, "resultList": result_list}


def _normalize_product_page(
    result: Any,
    page_index: int,
    page_size: int,
) -> Any:
    """将海外商品列表转换为统一分页结构。"""
    if not isinstance(result, dict) or "error" in result:
        return result
    product_list = result.get("productList")
    if not isinstance(product_list, list):
        return result
    total = result.get("productCount", len(product_list))
    start = (page_index - 1) * page_size
    return {
        "total": total,
        "resultList": product_list[start : start + page_size],
    }


DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict[str, Any]) -> Any:
    """
    调用 HandaaS Integrator Gateway，并返回响应中的 data。

    不向调用方泄露密钥、签名、网关响应正文或底层网络异常详情。
    """
    integrator_id = _credential("INTEGRATOR_ID")
    secret_id = _credential("SECRET_ID")
    secret_key = _credential("SECRET_KEY")

    if not integrator_id:
        return {"error": "INTEGRATOR_ID 未配置"}
    if not secret_id:
        return {"error": "SECRET_ID 未配置"}
    if not secret_key:
        return {"error": "SECRET_KEY 未配置"}
    if not product_id:
        return {"error": "Product ID 不能为空"}

    call_params = {
        "product_id": product_id,
        "secret_id": secret_id,
        "params": json.dumps(
            _compact_params(params),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    call_params["signature"] = _build_signature(call_params, secret_key)
    url = f"{GATEWAY_BASE_URL}/{quote(integrator_id, safe='')}"

    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(
            url,
            data=call_params,
            timeout=_request_timeout(),
        )
    except requests.RequestException:
        return {"error": "HandaaS 网关请求失败，请稍后重试"}

    if response.status_code != 200:
        return {
            "error": "HandaaS 网关返回非成功状态",
            "statusCode": response.status_code,
        }

    try:
        payload = response.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        return {"error": "HandaaS 网关返回了无法解析的响应"}

    if not isinstance(payload, dict):
        return {"error": "HandaaS 网关返回格式异常"}
    if "data" in payload:
        return payload["data"]

    message = payload.get("msgCN") or payload.get("message") or "HandaaS 网关未返回 data"
    error = {"error": message}
    if payload.get("code") is not None:
        error["code"] = payload["code"]
    return error


@mcp.tool(title="关键词查询企业", annotations=READ_ONLY_TOOL)
def goods_enterprise_search(
    matchKeyword: str,
    pageIndex: int = 1,
    pageSize: int = 10,
) -> dict[str, Any]:
    """
    按企业简称、品牌、产品或其他关键词查询候选企业。

    当用户输入简称且不能直接匹配企业时，先调用本工具，
    再将返回的企业全称、企业 ID 或统一社会信用代码用于商品类 Tool。

    返回:
    - total: 候选企业总数。
    - resultList: 企业名称、企业 ID、统一社会信用代码及基础信息。
    """
    if error := _pagination_error(pageIndex, pageSize):
        return error
    return _normalize_paged_result(
        call_api(
            PRODUCT_IDS["enterprise_search"],
            {
                "matchKeyword": matchKeyword,
                "pageIndex": pageIndex,
                "pageSize": pageSize,
            },
        )
    )


@mcp.tool(title="商品搜索", annotations=READ_ONLY_TOOL)
def goods_search(
    matchKeyword: str | None = None,
    source: Literal["retail", "overseas"] = "retail",
    pageIndex: int = 1,
    pageSize: int | None = None,
    eshopSource: str | None = None,
    eshopCategories: str | None = None,
    eshopSalesLevel: str | None = None,
    operationStatus: str = "全部",
    hasAssociateEnterprise: str = "全部",
) -> dict[str, Any]:
    """
    搜索零售商品或海外网店，用于选品、竞品发现和跨境渠道筛选。

    参数:
    - matchKeyword: 商品名、网店名或商品关键词。
    - source: retail=零售商品搜索；overseas=海外网店搜索。
    - pageIndex: 页码，从 1 开始。
    - pageSize: 每页数量，最大 50；retail 默认 10，overseas 默认 50。
    - eshopSource: 海外网店平台，仅 source=overseas 时使用。
    - eshopCategories: 海外商品类目，多个值用英文逗号分隔。
    - eshopSalesLevel: 海外网店销量等级。
    - operationStatus: 海外网店状态。
    - hasAssociateEnterprise: 是否有关联企业。

    返回:
    - 翻页结果仅包含 total 与 resultList 业务内容。
    """
    resolved_page_size = pageSize if pageSize is not None else (10 if source == "retail" else 50)
    if error := _pagination_error(pageIndex, resolved_page_size):
        return error

    if source == "retail":
        return _normalize_paged_result(
            call_api(
                PRODUCT_IDS["retail_search"],
                {
                    "matchKeyword": matchKeyword,
                    "pageIndex": pageIndex,
                    "pageSize": resolved_page_size,
                },
            )
        )

    return _normalize_paged_result(
        call_api(
            PRODUCT_IDS["overseas_search"],
            {
                "matchKeyword": matchKeyword,
                "eshopSource": eshopSource,
                "eshopCategories": eshopCategories,
                "eshopSalesLevel": eshopSalesLevel,
                "operationStatus": operationStatus,
                "hasAssociateEnterprise": hasAssociateEnterprise,
                "pageIndex": pageIndex,
                "pageSize": resolved_page_size,
            },
        )
    )


@mcp.tool(title="企业商品查询", annotations=READ_ONLY_TOOL)
def goods_enterprise_products(
    matchKeyword: str,
    productType: Literal["retail", "ecommerce"] = "retail",
    keywordType: KeywordType = "name",
    pageIndex: int = 1,
    pageSize: int | None = None,
) -> dict[str, Any]:
    """
    按企业标识查询零售商品或电商商品明细。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - productType: retail=企业零售商品，返回条码、品牌、上架日期和 GPC 分类；
      ecommerce=企业电商商品，返回商品名称、图片、价格和来源平台。
    - keywordType: matchKeyword 的主体类型。
    - pageIndex: 页码，从 1 开始。
    - pageSize: retail 最大 10、默认 10；ecommerce 最大 50、默认 50。

    返回:
    - total: 企业商品总数。
    - resultList: 当前页商品明细。
    """
    default_page_size = 10 if productType == "retail" else 50
    resolved_page_size = pageSize if pageSize is not None else default_page_size
    max_page_size = 10 if productType == "retail" else 50
    if error := _pagination_error(pageIndex, resolved_page_size, max_page_size):
        return error
    route = (
        "enterprise_retail_products"
        if productType == "retail"
        else "enterprise_ecommerce_products"
    )
    return _normalize_paged_result(
        call_api(
            PRODUCT_IDS[route],
            {
                "matchKeyword": matchKeyword,
                "keywordType": keywordType,
                "pageIndex": pageIndex,
                "pageSize": resolved_page_size,
            },
        )
    )


@mcp.tool(title="海外店铺商品查询", annotations=READ_ONLY_TOOL)
def goods_overseas_store_products(
    storeId: str,
    pageIndex: int = 1,
    pageSize: int = 50,
) -> dict[str, Any]:
    """
    按海外网店 ID 查询店铺商品，用于跨境选品和竞品目录研究。

    参数:
    - storeId: 由 goods_search(source=overseas) 返回的海外网店 _id。
    - pageIndex/pageSize: MCP 本地分页，pageSize 最大 50。

    返回:
    - total: 上游商品总数。
    - resultList: 当前页商品、评论、BSR、类目和链接信息。
    """
    if error := _pagination_error(pageIndex, pageSize):
        return error
    return _normalize_product_page(
        call_api(
            PRODUCT_IDS["overseas_store_products"],
            {"matchKeyword": storeId},
        ),
        pageIndex,
        pageSize,
    )


@mcp.tool(title="商品品牌分析", annotations=READ_ONLY_TOOL)
def goods_brand(
    matchKeyword: str,
    view: Literal["brand_detail", "product_overview"] = "brand_detail",
    keywordType: KeywordType = "name",
) -> dict[str, Any]:
    """
    查询美业企业品牌明细或品牌产品功效概况。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - view: brand_detail=品牌明细；product_overview=品牌产品概况。
    - keywordType: matchKeyword 的主体类型。
    """
    route = "brand_detail" if view == "brand_detail" else "brand_product_overview"
    return call_api(
        PRODUCT_IDS[route],
        {"matchKeyword": matchKeyword, "keywordType": keywordType},
    )


@mcp.tool(title="商品渠道分析", annotations=READ_ONLY_TOOL)
def goods_channel(
    matchKeyword: str,
    source: Literal["domestic_store", "global_store"] = "domestic_store",
    keywordType: KeywordType = "name",
    pageIndex: int = 1,
    pageSize: int = 50,
) -> dict[str, Any]:
    """
    查询企业国内电商店铺列表或国内外网店全局明细。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - source: domestic_store=国内电商店铺列表；global_store=国内外网店明细。
    - keywordType: matchKeyword 的主体类型。
    - pageIndex/pageSize: domestic_store 分页参数，pageSize 最大 50。
    """
    if source == "global_store":
        return call_api(
            PRODUCT_IDS["global_store_channel"],
            {"matchKeyword": matchKeyword, "keywordType": keywordType},
        )

    if error := _pagination_error(pageIndex, pageSize):
        return error
    return call_api(
        PRODUCT_IDS["domestic_store_channel"],
        {
            "matchKeyword": matchKeyword,
            "keywordType": keywordType,
            "pageIndex": pageIndex,
            "pageSize": pageSize,
        },
    )


def main(argv: list[str] | None = None) -> int:
    """启动 MCP 服务。"""
    arguments = sys.argv[1:] if argv is None else argv
    transport = arguments[0] if arguments else "stdio"
    if transport not in {"stdio", "sse", "streamable-http"}:
        print(
            "启动方式必须是 stdio、sse 或 streamable-http",
            file=sys.stderr,
        )
        return 2
    mcp.run(transport=transport)
    return 0




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def goods_patent_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据提供的企业信息查询企业的专利情况，包括专利状态分布、专利申请与授权趋势、以及按专利类型分布的专利数量等。此接口可用于企业内部专利管理与分析、行业竞争态势研究、以及投资者评估企业创新能力和技术储备时的数据支持。通常适用于需要了解企业在专利方面详细布局的场景，如市场分析、科技项目评估、以及法律诉讼风险评估等。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - patentDivAppLegalStat: 专利状态分布 类型：list of dict
        - patentCount: 专利数量 类型：int
        - patentDivAppLegal: 专利状态名称 类型：string
    - patentTypeAppTimeStat: 专利申请趋势 类型：list of dict
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - year: 年份 类型：string
    - patentTypePubTimeStat: 专利授权趋势 类型：list of dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - year: 年份 类型：string
    - patentTypeStat: 专利类型分布 类型：dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66d5b7df537c3f61d646c230', params)


@mcp.tool()
def goods_trademark_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业标识信息（如企业名称、注册号等），返回与该企业相关的商标概况信息，包括商标总数、商标类别、商标状态列表等。这一接口的主要用途在于帮助企业、法律顾问、知识产权代理机构、竞争对手和市场研究人员快速获取某企业的商标注册情况，以便进行市场分析、竞争对手跟踪、企业决策、风险评估及品牌保护等场景。这可用于企业在商标管理过程中，监控自己的商标资产，或用于竞争对手分析，通过了解竞争对手的商标布局判断其市场策略。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - tmTypeList: 涵盖商标类别 类型：list of string
    - tmCount: 商标数量 类型：int
    - tmNumberThisYear: 最近一年申请商标数 类型：int
    - tmInvalidNumber: 无效商标数 类型：int
    - tmStatusList: 商标状态列表 类型：list of srting
    - tmValidNumber: 有效商标数 类型：int
    - tmStatusStat: 商标状态统计 类型：dict
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('671357d127ab3417e1f3f21b', params)

if __name__ == "__main__":
    raise SystemExit(main())
