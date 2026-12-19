from collections import Counter
from dataclasses import dataclass
import math
import re
import unicodedata


class BM25Error(Exception):
    """BM25异常"""

    pass


@dataclass(frozen=True)
class BM25Document:
    """输入文档"""

    chunk_id: int
    document_id: int
    text: str
    heading: str | None = None


@dataclass(frozen=True)
class BM25Hit:
    """BM25检索结果"""

    chunk_id: int
    document_id: int
    score: float


ZH_RE = re.compile(r"[\u4e00-\u9fff]+")
TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+")

SINGLE_STOPWORDS = frozenset(
    {
        "的",
        "了",
        "在",
        "是",
        "我",
        "有",
        "和",
        "就",
        "不",
        "人",
        "都",
        "一",
        "吗",
        "呢",
        "吧",
        "把",
        "被",
        "给",
        "让",
        "对",
        "于",
        "与",
        "及",
        "或",
        "等",
        "也",
    }
)

DOUBLE_STOPWORDS = frozenset(
    {"请问", "怎么", "如何", "什么", "哪些", "是否", "可以", "需要", "一下", "关于"}
)
DOUBLE_STOPWORDS_RE = re.compile(
    "|".join(re.escape(w) for w in sorted(DOUBLE_STOPWORDS, key=len, reverse=True))
)


def tokenize_zh(text: str) -> list[str]:
    """中文轻分词"""
    if text is None or text.strip() == "":
        return []

    normalized_text = unicodedata.normalize("NFKC", text)
    feats = []
    for m in TOKEN_RE.finditer(normalized_text):
        s = m.group(0)
        if ZH_RE.fullmatch(s):  # 连续的中文拆分
            segments = [seg for seg in DOUBLE_STOPWORDS_RE.split(s) if seg]
            for seg in segments:
                # 单个汉字
                for char in seg:
                    if char in SINGLE_STOPWORDS:
                        continue
                    feats.append(char)
                # 相邻双字
                for i in range(len(seg) - 1):
                    bigram = seg[i : i + 2]
                    if bigram[0] in SINGLE_STOPWORDS or bigram[1] in SINGLE_STOPWORDS:
                        continue
                    feats.append(bigram)

        else:  # 英文数字连续词
            feats.append(s.lower())

    return feats


class BM25Index:
    """BM25索引"""

    def __init__(self, documents: list[BM25Document], k1: float = 1.5, b: float = 0.75):
        if k1 <= 0:
            raise BM25Error("k1 必须大于0")
        if b < 0 or b > 1:
            raise BM25Error("b 必须在[0,1]范围")
        self.documents = list(documents)
        self.k1 = k1
        self.b = b
        # 对文档进行分词
        self.docs_tokens = self._tokenize_docs()
        # 词频 记录当前文档中每个词分别出现了几次
        self.doc_tfs = [Counter(tokens) for tokens in self.docs_tokens]
        # 文档长度 记录当前文档中总共有多少个词
        self.doc_lens = [len(tokens) for tokens in self.docs_tokens]
        # 文档频率 包含某个词的文档总数
        self.df = self._compute_df()
        self.N = len(self.documents)
        self.avg_dl = (sum(self.doc_lens) / self.N) if self.N else 0
        self.idf = self._compute_IDF()

    def _tokenize_docs(self) -> list[list[str]]:
        """对文档进行分词"""
        docs_tokens = []
        for doc in self.documents:
            if doc.heading is not None and doc.heading.strip() != "":
                content = f"{doc.heading} {doc.text}"
            else:
                content = doc.text
            docs_tokens.append(tokenize_zh(content))
        return docs_tokens

    def _compute_df(self):
        """计算文档频率"""
        df_counter = Counter()
        for tf in self.doc_tfs:
            for term in tf:
                df_counter[term] += 1
        return df_counter

    def _compute_IDF(self):
        """计算逆文档频率"""
        idf = {}
        for term, df in self.df.items():
            idf[term] = math.log(1 + (self.N - df + 0.5) / (df + 0.5))
        return idf

    def _score(self, query_tokens: set[str], doc_index: int) -> float:
        """计算BM25分数"""
        score = 0.0
        doc_tf = self.doc_tfs[doc_index]
        doc_len = self.doc_lens[doc_index]

        for term in query_tokens:
            if term not in doc_tf:
                continue

            tf = doc_tf[term]
            idf = self.idf.get(term, 0)
            numerator = tf * (self.k1 + 1)
            denominator = tf + self.k1 * (1 - self.b + self.b * (doc_len / self.avg_dl))
            score += idf * (numerator / denominator)

        return score

    def search(
        self, query: str, *, top_k: int = 10, min_score: float = 0.0
    ) -> list[BM25Hit]:
        """检索"""
        if self.N == 0 or self.avg_dl == 0 or top_k <= 0:
            return []

        query_tokens = set(tokenize_zh(query))
        if not query_tokens:
            return []

        scores = []
        for i, doc in enumerate(self.documents):
            score = self._score(query_tokens, i)
            if score > min_score:
                scores.append(
                    BM25Hit(
                        chunk_id=doc.chunk_id, document_id=doc.document_id, score=score
                    )
                )
        # 按分数排序，取前top_k个
        scores.sort(key=lambda x: (-x.score, x.chunk_id))
        return scores[:top_k]
