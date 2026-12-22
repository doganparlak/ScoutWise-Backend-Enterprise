from __future__ import annotations

from api_module.chat_model import LUNA_6, create_chat_model
from player_pool_module.utilities import player_name_pattern

from report_module.scouting_evidence import sanitize_scouting_documents

from report_module.metric_validation import is_percentage, numeric, percentage, sanitize_percentages, valid_metric

from report_module.percentiles import build_domestic_percentiles
from report_module.progress import emit_progress, is_streaming
from report_module.rate_evidence import VERSION as RATE_EVIDENCE_VERSION, key as rate_metric_key, rate_value
import time

import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from sqlalchemy import text

from constants_module.constants import ROLE_LONG_TO_SHORT, ROLE_SHORT_TO_LONG
from report_module.prompts import report_system_prompt
from report_module.utilities import _first_non_empty, _normalize_roles, _score_candidate, norm_name

load_dotenv()

CHAT_LLM = create_chat_model(
    model=os.getenv("OPENAI_SCOUT_REPORT_MODEL", LUNA_6),
    api_key=os.environ["OPENAI_API_KEY"],
    temperature=0.3,
)

_report_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", report_system_prompt),
        ("human", "lang: {lang}\n\n{input_text}"),
    ]
)

report_chain = _report_prompt | CHAT_LLM | StrOutputParser()


_CONCLUSION_TITLES: Dict[str, Tuple[str, ...]] = {
    "en": (
        "Role & System",
        "Development Focus",
        "In-Game Adaptability",
        "In Possession",
        "Out of Possession",
    ),
    "tr": (
        "Rol & Sistem",
        "Gelişim Odağı",
        "Maç İçi Esneklik",
        "Toplu Oyunda",
        "Topsuz Oyunda",
    ),
}

_CONCLUSION_TITLE_ALIASES = tuple(
    title for titles in _CONCLUSION_TITLES.values() for title in titles
)
_CONCLUSION_ALIAS_PREFIX = re.compile(
    rf"^(?:{'|'.join(re.escape(title) for title in _CONCLUSION_TITLE_ALIASES)})\s*[:：]\s*",
    flags=re.IGNORECASE,
)
_NARRATIVE_SECTIONS = {
    "STRENGTHS",
    "POTENTIAL WEAKNESSES / CONCERNS",
    "CONCLUSION",
}


def _normalize_turkish_narrative_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title).strip()
    without_english_suffix = re.sub(
        r"\s*\([^()]*[A-Za-z][^()]*\)\s*$", "", title
    ).strip()
    return without_english_suffix or title


def _normalize_report_narrative_titles(report_text: str, lang: str) -> str:
    """Make machine-owned conclusion labels deterministic before persistence.

    The LLM owns the narrative, but it must not own UI terminology. Replacing the
    five ordered labels here also protects clients that do not translate report
    labels themselves. Removing aliases from the body prevents output such as
    ``Topsuz Oyunda: Topsuz Oyunda: ...`` when the model repeats a label.
    """
    titles = _CONCLUSION_TITLES.get(lang)
    if not titles or not report_text:
        return report_text

    lines = report_text.splitlines()
    in_conclusion = False
    narrative_section: Optional[str] = None
    bullet_index = 0
    normalized: List[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped in _NARRATIVE_SECTIONS:
            narrative_section = stripped
        elif stripped and not stripped.startswith("-") and stripped.isupper():
            narrative_section = None
        if stripped == "CONCLUSION":
            in_conclusion = True
            bullet_index = 0
            normalized.append(line)
            continue
        if in_conclusion and stripped and not stripped.startswith("-"):
            in_conclusion = False

        if in_conclusion and re.match(r"^\s*-\s+", line) and bullet_index < len(titles):
            item = re.sub(r"^\s*-\s+", "", line).strip()
            match = re.match(r"^[^:：]{2,60}[:：]\s*(.*)$", item)
            body = match.group(1).strip() if match else item
            while True:
                cleaned = _CONCLUSION_ALIAS_PREFIX.sub("", body, count=1).strip()
                if cleaned == body:
                    break
                body = cleaned
            normalized.append(f"- {titles[bullet_index]}: {body}")
            bullet_index += 1
            continue
        if lang == "tr" and narrative_section and re.match(r"^\s*-\s+", line):
            item = re.sub(r"^\s*-\s+", "", line).strip()
            match = re.match(r"^([^:：]+)[:：]\s*(.+)$", item)
            if match:
                title = _normalize_turkish_narrative_title(match.group(1))
                normalized.append(f"- {title}: {match.group(2).strip()}")
                continue
        normalized.append(line)

    return "\n".join(normalized)

ROLE_USAGE_CONSTRAINTS: Dict[str, Dict[str, Any]] = {
    "GK": {
        "allowed": "goalkeeper only",
        "forbidden": "outfield roles such as defender, midfielder, winger, forward, striker",
    },
    "LB": {
        "allowed": "left back / fullback only",
        "forbidden": "center midfield, number 8, winger, striker, center forward, goalkeeper",
    },
    "RB": {
        "allowed": "right back / fullback only",
        "forbidden": "center midfield, number 8, winger, striker, center forward, goalkeeper",
    },
    "CB": {
        "allowed": "center back only",
        "forbidden": "fullback, center midfield, number 8, winger, striker, center forward, goalkeeper",
    },
    "LM": {
        "allowed": "left midfield / wide midfielder only",
        "forbidden": "center back, fullback, defensive midfielder, striker, goalkeeper",
    },
    "RM": {
        "allowed": "right midfield / wide midfielder only",
        "forbidden": "center back, fullback, defensive midfielder, striker, goalkeeper",
    },
    "CDM": {
        "allowed": "defensive midfielder / holding midfielder only",
        "forbidden": "center forward, striker, winger, fullback, center back, goalkeeper",
    },
    "CM": {
        "allowed": "central midfielder / number 8 only",
        "forbidden": "center forward, striker, winger, fullback, center back, goalkeeper",
    },
    "CAM": {
        "allowed": "attacking midfielder / number 10 only",
        "forbidden": "center forward, striker, fullback, center back, goalkeeper",
    },
    "LW": {
        "allowed": "left winger / left wide forward only",
        "forbidden": "center midfield, number 8, defensive midfielder, fullback, center back, goalkeeper",
    },
    "RW": {
        "allowed": "right winger / right wide forward only",
        "forbidden": "center midfield, number 8, defensive midfielder, fullback, center back, goalkeeper",
    },
    "CF": {
        "allowed": "striker / center forward only",
        "forbidden": "center midfield, number 8, attacking midfielder, defensive midfielder, winger, fullback, center back, goalkeeper",
    },
}

ATTACK_LINE_PHASE_ROLES = {"LM", "RM", "LW", "RW", "CAM", "CF"}
CENTER_LINE_PHASE_ROLES = {"CDM", "CM"}
BACK_LINE_PHASE_ROLES = {"LB", "RB", "CB"}
WIDE_PHASE_ROLES = {"LW", "RW", "LM", "RM"}
FULLBACK_PHASE_ROLES = {"LB", "RB"}
ATTACK_LINE_PHASES = ["Progression", "Final Third", "High Block", "Mid Block"]
OUTFIELD_PHASES = ["Build-up", "Progression", "Final Third", "High Block", "Mid Block", "Low Block"]
GOALKEEPER_PHASES = ["Build-up", "Low Block"]
LEGACY_PHASE_CATEGORIES = {
    ("CF", "Forward Mid-Block Presser"): (
        "Fiziksel Ön Hat Savunucusu",
        {
            "name": "Physical Front-Line Defender",
            "description": "Merkezde fiziksel mücadeleyle rakibin rahat ilerlemesini engeller.",
            "metrics": ["Total Duels", "Duels Won", "Duels Won (%)", "Aerials Won", "Fouls", "Fouls Drawn"],
        },
    ),
    ("CAM", "Depth Runner"): (
        "Ara Pas Uzmanı",
        {
            "name": "Through-Ball Specialist",
            "description": "Savunma arkasına ve dar kanallara etkili paslar verir.",
            "metrics": ["Through Balls", "Through Balls Won", "Key Passes", "Big Chances Created", "Assists", "Assist Efficiency (%)"],
        },
    ),
    ("CDM", "Central Ball Carrier"): (
        "Oyun Yönü Değiştirici",
        {
            "name": "Switch-of-Play Player",
            "description": "Uzun paslarla baskıyı ters kanada taşır.",
            "metrics": ["Long Balls", "Long Balls Won", "Long Balls Won (%)", "Passes", "Accurate Passes"],
        },
    ),
    ("CDM", "Central Ball Carrier in Progression"): (
        "Denge Oyuncusu",
        {
            "name": "Balance Player",
            "description": "Takım ilerlerken top kaybına karşı savunma güvenliği sağlar.",
            "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Total Duels", "Duels Won"],
        },
    ),
    ("CDM", "Combination Midfielder"): (
        "Tempo Kontrolcüsü",
        {
            "name": "Tempo Controller",
            "description": "Pas hacmi ve top kullanımıyla oyunun ritmini belirler.",
            "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Touches", "Possession Lost"],
        },
    ),
    ("CDM", "Goal Contributor"): (
        "Skorer Ön Alan Katılımcısı",
        {
            "name": "Scoring Final-Third Contributor",
            "description": "Final bölgede hücuma katılarak gol ve asist katkısı üretir.",
            "metrics": ["Goals", "Assists", "Expected Goals", "Shots Total", "Shots On Target", "Shots On Target (%)", "Goal Conversion (%)", "Key Passes", "Big Chances Created", "Assist Efficiency (%)"],
        },
    ),
    ("CDM", "High-Block Passing-Lane Blocker"): (
        "Kontra Kesici",
        {
            "name": "Counter Breaker",
            "description": "Rakibin geçiş hücumunu ilk aşamada durdurur.",
            "metrics": ["Tackles", "Tackles Won", "Ball Recovery", "Fouls", "Yellow Cards", "Dribbled Past"],
        },
    ),
    ("CDM", "Central Mid-Block Presser"): (
        "İkili Mücadele Uzmanı",
        {
            "name": "Duel Specialist",
            "description": "Rakip oyuncularla bire bir mücadelelere girmeyi tercih eder. Fiziksel üstünlüğüyle top kazanır ve rakibin hücum devamlılığını bozar.",
            "metrics": ["Total Duels", "Duels Won", "Duels Won (%)", "Tackles", "Tackles Won", "Tackles Won (%)", "Aerials Won", "Aerials Won (%)", "Fouls"],
        },
    ),
    ("CDM", "Mid-Block Second-Ball Collector"): (
        "Alan Koruyucusu",
        {
            "name": "Space Protector",
            "description": "Takımın savunma blok bütünlüğünü korur. Boş alanları kapatır, rakibin merkezden ilerlemesini zorlaştırır ve savunma hattını destekler.",
            "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Blocked Shots", "Clearances", "Dribbled Past"],
        },
    ),
    ("CDM", "Low-Block Presser"): (
        "İkinci Top Kontrolcüsü",
        {
            "name": "Box Second-Ball Controller",
            "description": "Ceza sahası içinde veya çevresinde seken topları kontrol ederek savunma dengesini korur.",
            "metrics": ["Ball Recovery", "Aerials Won", "Duels Won", "Clearances", "Touches"],
        },
    ),
    ("CDM", "Low-Block Passing-Lane Blocker"): (
        "Ceza Sahası Önü Süpürücüsü",
        {
            "name": "Box-Edge Sweeper",
            "description": "Ceza sahası önündeki şut ve pas alanlarını kapatır.",
            "metrics": ["Interceptions", "Tackles", "Blocked Shots", "Ball Recovery", "Clearances"],
        },
    ),
    ("CDM", "Counter Initiator"): (
        "Geçiş Durdurucusu",
        {
            "name": "Transition Stopper",
            "description": "Ceza sahası çevresinde top kazanıldıktan sonra rakibin ikinci hücumunu engeller, ikinci baskıyı kırar ve savunma dengesini korur.",
            "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Duels Won", "Total Duels", "Clearances"],
        },
    ),
    ("CB", "Build-up"): (
        "Hat Kıran Stoper",
        {
            "name": "Line-Breaking Center-Back",
            "description": "Dikey ve uzun paslarla rakibin ilk baskı hattını aşar.",
            "metrics": ["Passes In Final Third", "Long Balls", "Long Balls Won", "Long Balls Won (%)", "Through Balls Won"],
        },
    ),
    ("CB", "Distributing Center-Back"): (
        "Oyun Yönü Değiştiren Stoper",
        {
            "name": "Switching Center-Back",
            "description": "Uzun paslarla hücum yönünü değiştirir.",
            "metrics": ["Long Balls", "Long Balls Won", "Long Balls Won (%)", "Passes", "Accurate Passes"],
        },
    ),
    ("CB", "Final-Third Switcher"): (
        "Hücum Arkası Toplayıcı",
        {
            "name": "Rest-Attack Collector",
            "description": "Rakibin uzaklaştırdığı topları yeniden kazanır.",
            "metrics": ["Ball Recovery", "Interceptions", "Aerials Won", "Touches", "Passes"],
        },
    ),
    ("CB", "Full-Back Covering Center-Back"): (
        "Hava Hakimi",
        {
            "name": "Aerial Dominator",
            "description": "Ortaları ve duran topları hava mücadelesiyle uzaklaştırır.",
            "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Clearances", "Clearance Offline"],
        },
    ),
    ("CB", "Counter Initiator"): (
        "Son Müdahale Stoperi",
        {
            "name": "Last-Action Center-Back",
            "description": "Kaleye giden şutlara veya son oyuncu koşularına kritik müdahaleler yapar.",
            "metrics": ["Last Man Tackle", "Blocked Shots", "Clearance Offline", "Clearances", "Error Lead To Goal", "Own Goals"],
        },
    ),
    ("GK", "Traditional Goalkeeper"): (
        "Güvenli Pas Kalecisi",
        {
            "name": "Safe-Passing Goalkeeper",
            "description": "Savunmadan çıkışta düşük riskli kısa paslarla takımın topa sahip olmasını sürdürür.",
            "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Touches", "Backward Passes", "Possession Lost", "Turn Over", "Error Lead To Shot", "Error Lead To Goal"],
        },
    ),
    ("GK", "Shot-Stopping Goalkeeper"): (
        "Çizgi Kalecisi",
        {
            "name": "Line Goalkeeper",
            "description": "Kaleye yakın pozisyon alarak ceza sahası içindeki şutlara karşı kaleyi korur.",
            "metrics": ["Goals Conceded", "Blocked Shots", "Rating", "Error Lead To Goal", "Error Lead To Shot", "Own Goals", "Match Count", "Minutes Played"],
        },
    ),
    ("CAM", "High-Block Passing-Lane Blocker"): (
        "Top Kazanıp Yaratıcılık Üreten Oyuncu",
        {
            "name": "Ball-Winning Creator",
            "description": "Önde kazanılan toplardan hızlı şekilde fırsat yaratır.",
            "metrics": ["Key Passes", "Big Chances Created", "Assists", "Shots Total", "Goals", "Ball Recovery"],
        },
    ),
    ("CAM", "Low-Block Passing-Lane Blocker"): (
        "Ceza Sahası Önü Savunucusu",
        {
            "name": "Box-Edge Defender",
            "description": "Merkezde şut ve ara pas alanlarını kapatır.",
            "metrics": ["Interceptions", "Tackles", "Blocked Shots", "Ball Recovery", "Total Duels"],
        },
    ),
    ("CAM", "Low-Block Presser"): (
        "İkinci Top Oyun Kurucusu",
        {
            "name": "Second-Ball Playmaker",
            "description": "Savunmadan uzaklaştırılan topları kazanıp oyunu yeniden başlatır.",
            "metrics": ["Ball Recovery", "Interceptions", "Touches", "Duels Won", "Accurate Passes (%)", "Possession Lost"],
        },
    ),
    ("WIDE", "Wide Line-Breaking Passer"): (
        "İlerletici Kanat",
        {
            "name": "Progressive Winger",
            "description": "Topu pas veya dripling yoluyla final bölgesine taşır.",
            "metrics": ["Passes In Final Third", "Successful Dribbles", "Accurate Passes", "Accurate Passes (%)", "Touches", "Possession Lost"],
        },
    ),
    ("WIDE", "Second-Ball Collector"): (
        "Önde Top Kazanan Kanat",
        {
            "name": "High Ball-Winning Winger",
            "description": "Rakip yarı sahada top kazanıp hızlı hücum üretir.",
            "metrics": ["Ball Recovery", "Interceptions", "Key Passes", "Assists", "Shots Total", "Big Chances Created"],
        },
    ),
    ("WIDE", "Wide Mid-Block Presser"): (
        "Geri Dönen Kanat",
        {
            "name": "Tracking Winger",
            "description": "Rakip bek ve kanat koşularını takip ederek orta blok bütünlüğünü korur.",
            "metrics": ["Tackles", "Interceptions", "Ball Recovery", "Total Duels", "Duels Won", "Dribbled Past", "Clearances"],
        },
    ),
    ("WIDE", "Wide Mid-Block Passing-Lane Blocker"): (
        "Koridor Savunucusu",
        {
            "name": "Channel Defender",
            "description": "Kanat koridorunu kapatıp rakibin çizgiden ilerlemesini sınırlar.",
            "metrics": ["Tackles Won", "Interceptions", "Blocked Shots", "Clearances", "Dribbled Past", "Ball Recovery"],
        },
    ),
    ("WIDE", "Box Support Winger"): (
        "Arka Direk Savunucusu",
        {
            "name": "Back-Post Defender",
            "description": "Ters kanattan gelen ortalarda arka direği savunur.",
            "metrics": ["Aerials", "Aerials Won", "Clearances", "Blocked Shots", "Ball Recovery"],
        },
    ),
    ("CM", "Combination Midfielder"): (
        "Oyun Yönlendirici",
        {
            "name": "Play Director",
            "description": "Uzun paslarla takımın hücum yönünü değiştirir.",
            "metrics": ["Long Balls", "Long Balls Won", "Long Balls Won (%)", "Passes", "Accurate Passes"],
        },
    ),
    ("CM", "Goal Contributor"): (
        "Hücum Sürekliliği Oyuncusu",
        {
            "name": "Attack-Sustaining Player",
            "description": "İkinci topları kazanarak hücumu yeniden başlatır.",
            "metrics": ["Ball Recovery", "Interceptions", "Shots Total", "Passes In Final Third", "Possession Lost"],
        },
    ),
    ("CM", "Central Front-Line Presser"): (
        "Ön Libero ve Stoper Presçisi",
        {
            "name": "Pivot-and-Center-Back Presser",
            "description": "Rakibin ön libero veya stoperlerine öne çıkarak baskı yapar.",
            "metrics": ["Tackles", "Tackles Won", "Interceptions", "Ball Recovery", "Total Duels", "Fouls"],
        },
    ),
    ("CM", "High-Block Passing-Lane Blocker"): (
        "Karşı Pres Oyuncusu",
        {
            "name": "Counter-Presser",
            "description": "Top kaybından sonra ilk baskıyı yapar.",
            "metrics": ["Tackles", "Tackles Won", "Ball Recovery", "Fouls", "Dribbled Past"],
        },
    ),
    ("CM", "Central Mid-Block Presser"): (
        "İkili Mücadele Uzmanı",
        {
            "name": "Duel Specialist",
            "description": "İkili mücadelelerle top kazanır ve rakip hücumu bozar.",
            "metrics": ["Total Duels", "Duels Won", "Duels Won (%)", "Tackles", "Tackles Won", "Tackles Won (%)", "Aerials Won", "Aerials Won (%)", "Fouls"],
        },
    ),
    ("CM", "Transition Connector"): (
        "Alan Koruyucusu",
        {
            "name": "Space Protector",
            "description": "Boş alanları kapatıp takımın savunma blok bütünlüğünü korur.",
            "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Blocked Shots", "Clearances", "Dribbled Past"],
        },
    ),
    ("CM", "Low-Block Presser"): (
        "İkinci Top Kazanan",
        {
            "name": "Second-Ball Winner",
            "description": "Uzaklaştırılan topların tekrar rakibe geçmesini önler.",
            "metrics": ["Ball Recovery", "Aerials Won", "Duels Won", "Clearances", "Touches"],
        },
    ),
    ("CM", "Low-Block Passing-Lane Blocker"): (
        "Ceza Sahası Önü Koruyucusu",
        {
            "name": "Box-Edge Protector",
            "description": "Ceza sahası önündeki merkez alanı savunur.",
            "metrics": ["Interceptions", "Tackles", "Blocked Shots", "Ball Recovery", "Total Duels"],
        },
    ),
    ("CM", "Counter Initiator"): (
        "Geçiş Durdurucusu",
        {
            "name": "Transition Stopper",
            "description": "Ceza sahası çevresinde top kazanıldıktan sonra rakibin ikinci hücumunu engeller, ikinci baskıyı kırar ve savunma dengesini korur.",
            "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Duels Won", "Total Duels", "Clearances"],
        },
    ),
    ("FB", "Progression Ball-Carrying Full-Back"): (
        "İlerletici Bek",
        {
            "name": "Progressive Full-Back",
            "description": "Topu pas veya dripling yoluyla final bölgesine taşır.",
            "metrics": ["Successful Dribbles", "Dribble Accuracy (%)", "Passes In Final Third", "Accurate Passes (%)", "Possession Lost"],
        },
    ),
    ("FB", "Counter-Preventing Full-Back"): (
        "Geri Pas Üreticisi",
        {
            "name": "Back-Pass Outlet",
            "description": "Çizgiye inip ceza sahası çevresine gol fırsatı hazırlayan paslar verir.",
            "metrics": ["Key Passes", "Assists", "Assist Efficiency (%)", "Big Chances Created", "Accurate Passes (%)"],
        },
    ),
    ("FB", "Wide Passing-Lane Blocker"): (
        "Kanatta Top Kazanan Bek",
        {
            "name": "Wide Ball-Winning Full-Back",
            "description": "Rakibi çizgiye sıkıştırıp topu geri kazanır.",
            "metrics": ["Ball Recovery", "Interceptions", "Total Duels", "Duels Won", "Fouls"],
        },
    ),
    ("FB", "Full-Back Mid-Block Presser"): (
        "Koridor Savunucusu",
        {
            "name": "Channel Defender",
            "description": "Rakibin kanattan ilerlemesini sınırlar.",
            "metrics": ["Tackles", "Tackles Won", "Interceptions", "Dribbled Past", "Total Duels", "Duels Won"],
        },
    ),
    ("FB", "Transition Full-Back"): (
        "Koşu Takipçisi",
        {
            "name": "Run Tracker",
            "description": "Rakip kanat oyuncusunun savunma arkasına koşularını takip eder.",
            "metrics": ["Interceptions", "Clearances", "Ball Recovery", "Aerials Won", "Fouls"],
        },
    ),
    ("FB", "Low-Block Presser"): (
        "Ceza Sahası Bire Bir Savunucusu",
        {
            "name": "Box One-v-One Defender",
            "description": "Ceza sahası içinde rakip kanat oyuncularıyla bire bir savunma yapar.",
            "metrics": ["Tackles", "Tackles Won", "Total Duels", "Duels Won", "Dribbled Past", "Fouls"],
        },
    ),
    ("FB", "Low-Block Passing-Lane Blocker"): (
        "Arka Direk Savunucusu",
        {
            "name": "Back-Post Defender",
            "description": "Ters kanattan gelen ortalarda arka direği korur.",
            "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Clearances", "Blocked Shots"],
        },
    ),
    ("FB", "Counter Initiator"): (
        "Tehlike Uzaklaştırıcı",
        {
            "name": "Danger Clearer",
            "description": "Ceza sahası içindeki topları güvenli bölgeye uzaklaştırır.",
            "metrics": ["Clearances", "Clearance Offline", "Blocked Shots", "Ball Recovery", "Error Lead To Goal", "Own Goals"],
        },
    ),
}
SECOND_BALL_COLLECTOR = {
    "name": "Second-Ball Collector",
    "description": "Ön alan baskısının arkasındaki seken topları kazanır.",
    "metrics": ["Ball Recovery", "Aerials Won", "Duels Won", "Touches"],
}
HIGH_BLOCK_PASSING_LANE_BLOCKER = {
    "name": "High-Block Passing-Lane Blocker",
    "description": "Ön alan presinde rakibin merkezden çıkış paslarını kapatır.",
    "metrics": ["Interceptions", "Ball Recovery", "Tackles Won"],
}
WIDE_HIGH_BLOCK_PASSING_LANE_BLOCKER = {
    "name": "Wide Passing-Lane Blocker",
    "description": "Rakibin bek ve kanat arasındaki pas bağlantısını sınırlar.",
    "metrics": ["Interceptions", "Ball Recovery", "Touches", "Tackles Won"],
}
LOW_BLOCK_PASSING_LANE_BLOCKER = {
    "name": "Low-Block Passing-Lane Blocker",
    "description": "Ceza sahası önünde rakibin içeriye oynayabileceği pas kanallarını kapatır.",
    "metrics": ["Interceptions", "Clearances", "Ball Recovery", "Dribbled Past"],
}
LOW_BLOCK_PRESSER = {
    "name": "Low-Block Presser",
    "description": "Alçak blok düzenini koruyarak ceza sahası önünde topu alan rakibe baskı yapar.",
    "metrics": ["Tackles Won", "Dribbled Past", "Tackles", "Fouls", "Clearances"],
}
COUNTER_INITIATOR = {
    "name": "Counter Initiator",
    "description": "Top kazanıldığında ilk yaratıcı pası veya driplingi yapar.",
    "metrics": ["Accurate Passes (%)", "Key Passes", "Through Balls Won", "Successful Dribbles", "Fouls Drawn", "Turn Over"],
}
BUILD_UP_BALL_CARRIER = {
    "name": "Central Ball Carrier",
    "description": "Dripling ile topu birinci bölgeden ikinci bölgeye taşır.",
    "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Dispossessed", "Fouls Drawn", "Possession Lost"],
}
PROGRESSION_BALL_CARRIER = {
    "name": "Central Ball Carrier in Progression",
    "description": "Top sürerek rakip orta saha hattını geçer.",
    "metrics": ["Successful Dribbles", "Dribble Accuracy (%)", "Fouls Drawn", "Dispossessed", "Possession Lost"],
}
COMBINATION_MIDFIELDER = {
    "name": "Combination Midfielder",
    "description": "Yakın takım arkadaşlarıyla kısa pas bağlantıları kurarak topun merkezden ilerlemesine yardım eder.",
    "metrics": ["Passes", "Accurate Passes (%)", "Touches", "Possession Lost"],
}
GOAL_CONTRIBUTOR = {
    "name": "Goal Contributor",
    "description": "Son üçte birde gol ve asistle doğrudan skor katkısı verir.",
    "metrics": ["Goals", "Assists"],
    "combined_metric_max": 0.7,
}
CENTRAL_MID_BLOCK_PRESSER = {
    "name": "Central Mid-Block Presser",
    "description": "Orta blokta merkezde topu alan rakibe baskı yapar.",
    "metrics": ["Tackles", "Tackles Won", "Total Duels", "Duels Won", "Fouls"],
}
BOX_ARRIVING_MIDFIELDER = {
    "name": "Box-Arriving Midfielder",
    "description": "İkinci dalga koşularıyla gol pozisyonuna girer.",
    "metrics": ["Goals", "Goal Conversion (%)", "Fouls Drawn", "Expected Goals", "Shot Quality (%)"],
}
PHASE_ROLE_TAXONOMY: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
    "GK": {
        "Build-up": [
            {
                "name": "Traditional Goalkeeper",
                "description": "Geriden oyun kurulumuna sınırlı katılır ve ayağına gelen toplarda basit pasları tercih eder.",
                "metrics": ["Passes", "Touches"],
                "lower_is_better": True,
            },
            {
                "name": "Long-Distribution Goalkeeper",
                "description": "Rakibin baskısını uzun paslarla aşarak topu doğrudan orta saha veya hücum hattına ulaştırmaya çalışır.",
                "metrics": ["Long Balls", "Long Balls Won (%)", "Long Balls Won", "Turn Over"],
            },
            {
                "name": "Playmaking Goalkeeper",
                "description": "Kısa ve uzun pasları birlikte kullanır; rakibin baskısına göre çıkış yönünü belirler ve takımın oyun kurulumuna aktif olarak katılır.",
                "metrics": ["Touches", "Passes", "Accurate Passes (%)", "Possession Lost", "Error Lead To Shot"],
            },
        ],
        "Low Block": [
            {
                "name": "Shot-Stopping Goalkeeper",
                "description": "Kaleye yakın konumlanır ve özellikle ceza sahası içinden gelen şutları kurtarır.",
                "metrics": ["Saves", "Saves Insidebox", "Goals Conceded", "Error Lead To Goal", "Error Lead To Shot"],
            },
            {
                "name": "Box-Commanding Goalkeeper",
                "description": "Ortalar, duran toplar ve hava toplarında ceza sahasına müdahale eder; hava toplarında fiziksel üstünlük kurarak savunmanın üzerindeki baskıyı azaltır.",
                "metrics": [
                    "Aerials",
                    "Aerials Won",
                    "Aerials Won (%)",
                    "Clearances",
                    "Clearance Offline",
                    "Ball Recovery",
                    "Total Duels",
                    "Duels Won",
                    "Duels Won (%)",
                ],
            },
            {
                "name": "Last-Action Goalkeeper",
                "description": "Savunma hattı geçildiğinde son müdahaleyi yapan oyuncudur; kritik pozisyonlarda topu uzaklaştırır ve doğrudan gole veya şuta yol açabilecek hataları sınırlamaya çalışır.",
                "metrics": [
                    "Last Man Tackle",
                    "Clearances",
                    "Clearance Offline",
                    "Ball Recovery",
                    "Goals Conceded",
                    "Error Lead To Goal",
                    "Error Lead To Shot",
                    "Fouls",
                    "Penalties Committed",
                ],
            },
        ],
    },
    "CF": {
        "Build-up": [
            {"name": "Defense-Pinning Forward", "description": "Rakip stoperleri geriye iterek takımın ilk bölgeden çıkmasına alan sağlar.", "metrics": ["Total Duels", "Fouls Drawn", "Touches", "Shots Total"]},
            {"name": "Depth-Running Forward", "description": "İlk bölgeden atılacak dikey paslar için savunma arkasına koşu tehdidi sunar.", "metrics": ["Touches", "Fouls Drawn", "Possession Lost", "Offsides"]},
            {"name": "Long-Ball Target", "description": "Uzun paslarda hedef olur; hava ve fiziksel mücadelelerle ikinci top fırsatı sağlar.", "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Total Duels", "Duels Won", "Duels Won (%)", "Long Balls Won", "Fouls Drawn", "Possession Lost"]},
        ],
        "Progression": [
            {"name": "Depth-Running Forward", "description": "İkinci bölgede savunma arkasına koşularla dikey pas seçeneği oluşturur.", "metrics": ["Shots Total", "Shots On Target", "Expected Goals", "Dispossessed", "Offsides"]},
            {"name": "Ball-Securing Forward", "description": "Sırtı dönük oyunda topu koruyarak takım arkadaşlarının hücuma katılmasını sağlar.", "metrics": ["Total Duels", "Duels Won", "Duels Won (%)", "Dispossessed", "Possession Lost", "Fouls Drawn", "Accurate Passes (%)"]},
            {"name": "Link Forward", "description": "İkinci bölgede topu kanatlara veya hücum orta sahasına aktararak hücum bağlantısını kurar.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Key Passes", "Assists", "Touches", "Turn Over"]},
        ],
        "Final Third": [
            {"name": "Finishing Forward", "description": "Ceza sahasında şut kalitesi, gol üretimi ve bitiricilik verimliliğiyle öne çıkar.", "metrics": ["Goals", "Expected Goals", "Expected Goals On Target", "Shooting Performance", "Goal Conversion (%)", "On-Target to Goal Conversion (%)", "Shots On Target (%)", "Shot Quality (%)", "Aerials Won", "Aerials Won (%)", "Big Chances Missed"]},
            {"name": "Service Forward", "description": "Sonlandırıcı rolün yanında takım arkadaşlarına pozisyon hazırlayan bağlantı oyuncusu olur.", "metrics": ["Assists", "Key Passes", "Assist Efficiency (%)", "Big Chances Created", "Accurate Passes (%)", "Through Balls", "Through Balls Won", "Aerials Won", "Duels Won", "Fouls Drawn"]},
        ],
        "High Block": [
            {"name": "Front-Line Presser", "description": "Rakip stoper ve kaleciye direkt baskı uygular.", "metrics": ["Tackles", "Tackles Won", "Tackles Won (%)", "Interceptions", "Ball Recovery", "Fouls", "Total Duels"]},
            {"name": "Passing-Lane Blocker", "description": "Rakibin merkez ve stoper bağlantılarını pas açılarını kapatarak sınırlar.", "metrics": ["Interceptions", "Ball Recovery", "Touches"]},
        ],
        "Mid Block": [
            {"name": "Holding-Midfield Blocker", "description": "Rakibin stoper ile ön libero arasındaki pas bağlantısını kapatır.", "metrics": ["Interceptions", "Dribbled Past", "Ball Recovery", "Duels Won"]},
            {"name": "Transition Threat", "description": "Takım topu kazandığında hızlı hücum için ileri pozisyonunu korur.", "metrics": ["Offsides", "Shots Total", "Fouls Drawn", "Touches", "Dispossessed", "Possession Lost"]},
            {"name": "Forward Mid-Block Presser", "description": "Orta blokta öne çıkarak rakibin topla merkezden ilerlemesini zorlaştırır.", "metrics": ["Tackles", "Tackles Won", "Interceptions", "Ball Recovery", "Fouls"]},
        ],
        "Low Block": [
            {"name": "Counter-Outlet Forward", "description": "Takım savunmadan çıktığında ilk hedef oyuncu olur.", "metrics": ["Aerials Won", "Duels Won", "Fouls Drawn", "Accurate Passes (%)", "Possession Lost", "Touches"]},
            {"name": "Set-Piece Defender", "description": "Ceza sahası savunmasında hava toplarına ve uzaklaştırmalara destek verir.", "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Clearances", "Blocked Shots", "Ball Recovery"]},
            {"name": "Hold-Up Outlet Forward", "description": "Top kazanıldığında ilk pası veya uzun topu koruyarak takımın bloktan çıkmasını sağlar.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Total Duels", "Fouls Drawn", "Dispossessed", "Turn Over"]},
        ],
    },
    "WIDE": {
        "Build-up": [
            {"name": "Width-Holding Winger", "description": "Çizgi genişliğini koruyarak ilk bölgeden pasla çıkışa yardım eder.", "metrics": ["Touches", "Total Crosses", "Fouls Drawn", "Passes"]},
            {"name": "Link-Up Winger", "description": "Bek ve merkez oyuncularıyla güvenli pas bağlantıları oluşturur.", "metrics": ["Passes", "Accurate Passes (%)", "Backward Passes", "Possession Lost", "Turn Over"]},
        ],
        "Progression": [
            {"name": "One-v-One Winger", "description": "Rakip oyuncuları dripling ile geçerek savunma dengesini bozar.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Fouls Drawn", "Dispossessed", "Possession Lost"]},
            {"name": "Wide Line-Breaking Passer", "description": "İleri paslarla rakip orta saha hattını aşarak topu son üçte bire taşır.", "metrics": ["Passes In Final Third", "Accurate Passes (%)", "Through Balls Won"]},
            {"name": "Combination Winger", "description": "Bek, orta saha ve hücum oyuncularıyla kısa pas bağlantıları kurar.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Key Passes", "Through Balls", "Through Balls Won", "Assists"]},
        ],
        "Final Third": [
            {"name": "Touchline Creator", "description": "Kanattan orta ve servis üretimine odaklanır.", "metrics": ["Total Crosses", "Accurate Crosses", "Successful Crosses (%)", "Assists", "Big Chances Created", "Assist Efficiency (%)"]},
            {"name": "Inside Forward", "description": "İçe kat ederek şut ve gol tehdidi oluşturur.", "metrics": ["Shots Total", "Shots On Target", "Shots On Target (%)", "Expected Goals", "Shooting Performance", "Goal Conversion (%)", "Goals"]},
            {"name": "Creative Winger", "description": "Son pas, kilit pas ve büyük şans yaratımıyla öne çıkar.", "metrics": ["Key Passes", "Assists", "Assist Efficiency (%)", "Big Chances Created", "Through Balls", "Through Balls Won", "Passes In Final Third"]},
        ],
        "High Block": [
            {"name": "Full-Back Presser", "description": "Rakip beke doğrudan baskı uygular.", "metrics": ["Tackles", "Tackles Won", "Tackles Won (%)", "Interceptions", "Ball Recovery", "Fouls"]},
            WIDE_HIGH_BLOCK_PASSING_LANE_BLOCKER,
            SECOND_BALL_COLLECTOR,
        ],
        "Mid Block": [
            {"name": "Wide Mid-Block Presser", "description": "Orta blokta kanatta topu alan rakibe baskı yapar.", "metrics": ["Tackles", "Tackles Won", "Total Duels", "Duels Won", "Fouls"]},
            {"name": "Wide Mid-Block Passing-Lane Blocker", "description": "Orta blokta rakibin kanada ve kanattan merkeze oynadığı pas yollarını kapatır.", "metrics": ["Interceptions", "Ball Recovery"]},
            {"name": "Transition Winger", "description": "Top kazanıldığında hızlı şekilde hücuma çıkar.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Passes In Final Third", "Key Passes", "Fouls Drawn", "Possession Lost"]},
        ],
        "Low Block": [
            {"name": "Full-Back Supporter", "description": "Kendi bekine ikili savunmada destek verir.", "metrics": ["Tackles", "Tackles Won", "Interceptions", "Total Duels", "Duels Won", "Dribbled Past"]},
            {"name": "Box Support Winger", "description": "Ceza sahasına geri dönerek ortaların, şutların ve ikinci topların savunulmasına destek verir.", "metrics": ["Aerials Won", "Aerials Won (%)", "Clearances", "Blocked Shots", "Ball Recovery"]},
            {"name": "Counter Carrier", "description": "Top kazanıldığında dripling veya ileri pasla kontrayı başlatır.", "metrics": ["Successful Dribbles", "Dribble Accuracy (%)", "Accurate Passes (%)", "Passes In Final Third", "Fouls Drawn", "Dispossessed"]},
        ],
    },
    "CAM": {
        "Build-up": [
            {"name": "Between-Lines Connector", "description": "Savunma ve orta saha hatları arasında pas bağlantısı oluşturur.", "metrics": ["Touches", "Passes", "Accurate Passes", "Accurate Passes (%)", "Backward Passes", "Turn Over", "Possession Lost"]},
            {"name": "Drifting Playmaker", "description": "Kanada açılarak genişlik sağlar ve ilk baskı hattından çıkışa yardım eder.", "metrics": ["Long Balls Won", "Aerials", "Aerials Won", "Aerials Won (%)", "Passes", "Accurate Passes", "Accurate Passes (%)", "Touches", "Fouls Drawn"]},
        ],
        "Progression": [
            {"name": "Between-Lines Playmaker", "description": "Rakip orta saha ve savunma hattı arasında top alır.", "metrics": ["Touches", "Passes In Final Third", "Key Passes", "Fouls Drawn", "Dispossessed", "Accurate Passes (%)"]},
            {"name": "Depth Runner", "description": "Rakip orta saha hattının arkasına topsuz koşuyla pas seçeneği oluşturur; katkısı doğrudan koşu verisi yerine hücum sinyalleriyle tahmin edilir.", "metrics": ["Expected Goals", "Fouls Drawn", "Shots On Target"]},
            {"name": "Central Dribbler", "description": "Top sürerek rakip orta saha hattını aşar.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Fouls Drawn", "Dispossessed", "Possession Lost"]},
        ],
        "Final Third": [
            {"name": "Final-Pass Creator", "description": "Kilit pas ve asist üretimiyle hücumu tamamlar.", "metrics": ["Assists", "Key Passes", "Big Chances Created", "Assist Efficiency (%)", "Through Balls Won", "Passes In Final Third"]},
            {**BOX_ARRIVING_MIDFIELDER, "name": "Second Forward"},
            {"name": "Shooting Threat", "description": "Ceza sahası çevresinden düzenli şut üretir.", "metrics": ["Shots Total", "Shots On Target (%)", "Shooting Performance"]},
        ],
        "High Block": [
            {"name": "Pivot-and-Center-Back Presser", "description": "Rakip ön libero veya stoperlere baskı yaparak merkezden oyun kurmayı bozar.", "metrics": ["Interceptions", "Tackles", "Tackles Won", "Ball Recovery", "Fouls", "Total Duels"]},
            SECOND_BALL_COLLECTOR,
            HIGH_BLOCK_PASSING_LANE_BLOCKER,
        ],
        "Mid Block": [
            {"name": "Central Passing-Lane Blocker", "description": "Rakibin merkezden hat kıran paslarını sınırlar.", "metrics": ["Interceptions", "Ball Recovery", "Touches", "Total Duels", "Duels Won"]},
            {"name": "Press Trigger", "description": "Hatalı pas veya geri paslarda baskıyı başlatır.", "metrics": ["Tackles", "Tackles Won", "Interceptions", "Ball Recovery", "Fouls"]},
            {"name": "Transition Playmaker", "description": "Top kazanıldığında hücumcuları hızlı şekilde oyuna sokar.", "metrics": ["Key Passes", "Through Balls", "Through Balls Won", "Passes In Final Third", "Assists"]},
        ],
        "Low Block": [
            LOW_BLOCK_PASSING_LANE_BLOCKER,
            LOW_BLOCK_PRESSER,
            COUNTER_INITIATOR,
        ],
    },
    "CM": {
        "Build-up": [
            {"name": "First-Pass Player", "description": "Stoperlerden top alarak takımın oyun kurulumunu başlatır.", "metrics": ["Touches", "Passes", "Accurate Passes", "Accurate Passes (%)", "Backward Passes", "Possession Lost"]},
            {"name": "Press-Breaking Passer", "description": "Baskı hattının arkasına pas atarak oyunu ilerletir.", "metrics": ["Accurate Passes", "Accurate Passes (%)", "Long Balls", "Long Balls Won", "Through Balls Won", "Turn Over"]},
            BUILD_UP_BALL_CARRIER,
        ],
        "Progression": [
            {"name": "Vertical Passer", "description": "Merkezden final bölgesine hat kıran paslar verir.", "metrics": ["Passes In Final Third", "Key Passes", "Through Balls", "Through Balls Won", "Accurate Passes (%)"]},
            COMBINATION_MIDFIELDER,
            PROGRESSION_BALL_CARRIER,
        ],
        "Final Third": [
            {"name": "Front-Line Connector", "description": "Ceza sahası çevresinde pas dolaşımını sürdürür.", "metrics": ["Passes In Final Third", "Accurate Passes", "Accurate Passes (%)", "Key Passes", "Touches"]},
            BOX_ARRIVING_MIDFIELDER,
            GOAL_CONTRIBUTOR,
        ],
        "High Block": [
            {"name": "Central Front-Line Presser", "description": "Öne çıkarak rakibin oyun kuran oyuncularına baskı yapar.", "metrics": ["Tackles", "Tackles Won", "Interceptions", "Ball Recovery", "Total Duels", "Fouls"]},
            {"name": "Second-Ball Winner", "description": "Pres sonrası seken topları kazanır.", "metrics": ["Ball Recovery", "Duels Won", "Aerials Won", "Interceptions", "Touches"]},
            HIGH_BLOCK_PASSING_LANE_BLOCKER,
        ],
        "Mid Block": [
            CENTRAL_MID_BLOCK_PRESSER,
            {"name": "Passing-Lane Blocker", "description": "Rakibin merkez ve hatlar arasındaki pas bağlantılarını kapatarak oyunun yönünü belirler. Doğrudan topa gitmekten çok doğru pozisyon alarak rakibin ilerlemesini zorlaştırır.", "metrics": ["Interceptions", "Ball Recovery", "Touches", "Tackles", "Accurate Passes (%)"]},
            {"name": "Transition Connector", "description": "Orta blokta kazanılan topu ileri pasla veya taşıyarak hücuma bağlar.", "metrics": ["Passes In Final Third", "Through Balls Won", "Successful Dribbles", "Key Passes"]},
        ],
        "Low Block": [
            LOW_BLOCK_PRESSER,
            LOW_BLOCK_PASSING_LANE_BLOCKER,
            COUNTER_INITIATOR,
        ],
    },
    "CDM": {
        "Build-up": [
            {"name": "Defensive Link Player", "description": "Stoperlerle orta saha arasında pas istasyonu olur.", "metrics": ["Touches", "Backward Passes", "Accurate Passes (%)", "Possession Lost"]},
            {"name": "First-Pass Specialist", "description": "Baskı altında oyunu güvenli ve doğru paslarla başlatır.", "metrics": ["Accurate Passes (%)", "Long Balls", "Long Balls Won", "Long Balls Won (%)", "Turn Over", "Error Lead To Shot"]},
            BUILD_UP_BALL_CARRIER,
        ],
        "Progression": [
            {"name": "Vertical Playmaker", "description": "Merkezden hücum hattına dikey paslar verir.", "metrics": ["Passes In Final Third", "Through Balls", "Through Balls Won", "Accurate Passes (%)", "Key Passes"]},
            PROGRESSION_BALL_CARRIER,
            COMBINATION_MIDFIELDER,
        ],
        "Final Third": [
            {"name": "Rest-Defense Player", "description": "Takım hücum ederken kontra hücumlara karşı pozisyon alır.", "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Tackles Won", "Fouls"]},
            GOAL_CONTRIBUTOR,
            {"name": "Attack Redirector", "description": "Geri dönen toplarla hücum yönünü yeniden kurar.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Long Balls Won", "Passes In Final Third"]},
        ],
        "High Block": [
            {"name": "Central Presser", "description": "Rakip orta saha oyuncusuna baskı uygular.", "metrics": ["Tackles", "Tackles Won", "Interceptions", "Total Duels", "Fouls"]},
            HIGH_BLOCK_PASSING_LANE_BLOCKER,
            {"name": "Press-Cover Player", "description": "Ön alan baskısının arkasındaki boşluğu korur.", "metrics": ["Ball Recovery", "Interceptions", "Aerials Won", "Duels Won", "Touches"]},
        ],
        "Mid Block": [
            CENTRAL_MID_BLOCK_PRESSER,
            {"name": "Passing-Lane Blocker", "description": "Rakibin merkez ve hatlar arasındaki pas bağlantılarını kapatarak oyunun yönünü belirler. Doğrudan topa gitmekten çok doğru pozisyon alarak rakibin ilerlemesini zorlaştırır.", "metrics": ["Interceptions", "Ball Recovery", "Touches", "Tackles", "Accurate Passes (%)"]},
            {"name": "Mid-Block Second-Ball Collector", "description": "Orta blokta müdahale ya da hava mücadelesinden seken topları kazanır.", "metrics": ["Ball Recovery", "Aerials Won", "Duels Won", "Clearances"]},
        ],
        "Low Block": [
            LOW_BLOCK_PRESSER,
            LOW_BLOCK_PASSING_LANE_BLOCKER,
            COUNTER_INITIATOR,
        ],
    },
    "FB": {
        "Build-up": [
            {"name": "Safe-Passing Full-Back", "description": "Baskı altında düşük riskli ve doğru paslarla oyun kurulumunu sürdürür.", "metrics": ["Accurate Passes (%)", "Possession Lost", "Turn Over", "Dispossessed", "Error Lead To Shot", "Error Lead To Goal"]},
            {"name": "Ball-Carrying Full-Back", "description": "Dripling yoluyla ilk baskı hattını aşar.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Fouls Drawn", "Dispossessed"]},
            {"name": "Wide Outlet Full-Back", "description": "Kanatta geniş pas seçeneği oluşturarak ilk bölgeden çıkışı sağlar.", "metrics": ["Touches", "Passes", "Accurate Passes", "Accurate Passes (%)", "Backward Passes"]},
        ],
        "Progression": [
            {"name": "Overlapping Full-Back", "description": "Kanat oyuncusunun dışından ileri koşular yapar.", "metrics": ["Touches", "Total Crosses", "Passes In Final Third", "Successful Dribbles", "Fouls Drawn"]},
            {"name": "Combination Full-Back", "description": "Kanat ve merkez oyuncularıyla pas bağlantıları kurar.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Key Passes", "Through Balls Won"]},
            {"name": "Progression Ball-Carrying Full-Back", "description": "Top sürerek rakip orta saha hattını aşar ve hücumu ileri taşır.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Fouls Drawn", "Dispossessed", "Possession Lost"]},
        ],
        "Final Third": [
            {"name": "Crossing Full-Back", "description": "Kanattan ceza sahasına servis üretir.", "metrics": ["Total Crosses", "Accurate Crosses", "Successful Crosses (%)", "Assists", "Big Chances Created"]},
            {"name": "Inverted-Channel Full-Back", "description": "Yarı koridora girerek pas bağlantısı kurar ve merkezde sayısal üstünlük oluşturur.", "metrics": ["Passes In Final Third", "Passes", "Accurate Passes", "Accurate Passes (%)", "Key Passes", "Through Balls", "Through Balls Won", "Touches", "Possession Lost"]},
            {"name": "Counter-Preventing Full-Back", "description": "Takım hücum ederken topun gerisinde konumlanıp olası top kaybı sonrası rakibin kontra çıkışını sınırlar.", "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Tackles Won", "Fouls"]},
        ],
        "High Block": [
            {"name": "High-Pressing Full-Back", "description": "Rakip kanat veya bek oyuncusuna önden baskı yapar.", "metrics": ["Tackles", "Tackles Won", "Tackles Won (%)", "Interceptions", "Ball Recovery"]},
            WIDE_HIGH_BLOCK_PASSING_LANE_BLOCKER,
            {"name": "High-Line Defender", "description": "Savunma arkasına atılan topları karşılar.", "metrics": ["Interceptions", "Ball Recovery", "Clearances", "Aerials Won", "Dribbled Past"]},
        ],
        "Mid Block": [
            {"name": "Full-Back Mid-Block Presser", "description": "Orta blokta kanatta topu alan rakibe baskı yapar.", "metrics": ["Tackles", "Tackles Won", "Total Duels", "Duels Won", "Fouls"]},
            {"name": "Passing-Lane Blocker", "description": "Bek, kanat ve merkez arasındaki pas bağlantılarını kapatır.", "metrics": ["Interceptions", "Ball Recovery", "Touches", "Tackles", "Clearances", "Dribbled Past"]},
            {"name": "Transition Full-Back", "description": "Orta blokta kazanılan topu kanattan ileri pasla veya taşıyarak hücuma bağlar.", "metrics": ["Passes In Final Third", "Through Balls Won", "Successful Dribbles", "Key Passes"]},
        ],
        "Low Block": [
            LOW_BLOCK_PRESSER,
            LOW_BLOCK_PASSING_LANE_BLOCKER,
            COUNTER_INITIATOR,
        ],
    },
    "CB": {
        "Build-up": [
            {"name": "Safe Playmaking Center-Back", "description": "Savunmadan doğru ve güvenli paslarla oyunu başlatır.", "metrics": ["Passes", "Accurate Passes", "Accurate Passes (%)", "Touches", "Possession Lost", "Error Lead To Goal"]},
            {"name": "Ball-Carrying Center-Back", "description": "Rakip baskı yapmadığında dripling ile alan kazanır.", "metrics": ["Dribble Attempts", "Successful Dribbles", "Dribble Accuracy (%)", "Dispossessed", "Turn Over"]},
        ],
        "Progression": [
            {"name": "Vertical-Passing Center-Back", "description": "Topu doğrudan orta saha veya hücum hattına aktarır.", "metrics": ["Passes In Final Third", "Key Passes", "Through Balls Won", "Accurate Passes (%)"]},
            {"name": "Distributing Center-Back", "description": "Savunmadan pas dağıtımını yönetir ve uzun pasla oyunun yönünü değiştirir.", "metrics": ["Passes", "Accurate Passes (%)", "Touches", "Long Balls Won", "Possession Lost"]},
            {"name": "Defensive-Balance Center-Back", "description": "Takım ilerlerken geride alan ve geçiş güvenliği sağlar.", "metrics": ["Interceptions", "Ball Recovery", "Tackles", "Total Duels", "Duels Won"]},
        ],
        "Final Third": [
            {"name": "Set-Piece Threat", "description": "Korner ve serbest vuruşlarda hava topu tehdidi oluşturur.", "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Shots Total", "Goals"]},
            {"name": "Final-Third Switcher", "description": "Geri gelen topu karşı kanada aktararak son üçte birde hücumun yönünü değiştirir.", "metrics": ["Long Balls Won (%)", "Long Balls", "Passes In Final Third", "Key Passes"]},
            {"name": "Counter Stopper", "description": "Top kaybında rakibin hızlı hücumunu erken keser.", "metrics": ["Interceptions", "Tackles", "Last Man Tackle", "Ball Recovery", "Fouls", "Yellow Cards"]},
        ],
        "High Block": [
            {"name": "High-Line Center-Back", "description": "Savunma çizgisini önde tutarak takım boyunu kısaltır.", "metrics": ["Interceptions", "Offsides Provoked", "Clearances", "Ball Recovery", "Touches"]},
            {"name": "Long-Ball Defender", "description": "Rakibin baskıdan çıkmak için kullandığı uzun topları karşılar.", "metrics": ["Aerials", "Aerials Won", "Aerials Won (%)", "Clearances", "Duels Won"]},
            {"name": "Depth Defender", "description": "Savunma arkasındaki koşuları ve boş alanı kontrol eder.", "metrics": ["Interceptions", "Last Man Tackle", "Clearances", "Ball Recovery", "Fouls", "Error Lead To Goal"]},
        ],
        "Mid Block": [
            {"name": "Forward Marker", "description": "Rakip santraforla fiziksel mücadele ederek top almasını engeller.", "metrics": ["Total Duels", "Duels Won", "Duels Won (%)", "Aerials Won", "Fouls", "Fouls Drawn"]},
            {"name": "Through-Ball Defender", "description": "Savunma arkasına atılan pasları keser.", "metrics": ["Interceptions", "Ball Recovery", "Clearances", "Last Man Tackle", "Error Lead To Shot"]},
            {"name": "Defensive Organizer", "description": "Pozisyonunu koruyarak savunma hattının dengesini sağlar.", "metrics": ["Interceptions", "Clearances", "Blocked Shots", "Goals Conceded", "Error Lead To Goal", "Rating"]},
        ],
        "Low Block": [
            {"name": "Box Defender", "description": "Ceza sahası içinde şut, pas ve fiziksel mücadelelere müdahale eder.", "metrics": ["Clearances", "Blocked Shots", "Aerials Won", "Interceptions", "Clearance Offline"]},
            {"name": "Full-Back Covering Center-Back", "description": "Bek dışarı çıktığında bek ile stoper arasındaki boşluğu kapatır.", "metrics": ["Tackles", "Tackles Won", "Dribbled Past", "Total Duels", "Interceptions"]},
            COUNTER_INITIATOR,
        ],
    },
}

NEGATIVE_METRIC_RANGES: Dict[str, Tuple[float, float]] = {
    "Goals Conceded": (0, 2),
    "Penalties Committed": (0, 0.15),
    "Penalties Missed": (0, 0.15),
    "Shots Off Target": (0, 2.5),
    "Big Chances Missed": (0, 1),
    "Aerials Lost": (0, 4),
    "Duels Lost": (0, 6),
    "Fouls": (0, 2),
    "Dispossessed": (0, 5),
    "Dribbled Past": (0, 2),
    "Turn Over": (0, 3),
    "Possession Lost": (0, 20),
    "Offsides": (0, 0.3),
    "Own Goals": (0, 0.2),
    "Error Lead To Goal": (0, 0.25),
    "Error Lead To Shot": (0, 0.4),
    "Yellow Cards": (0, 0.4),
    "Yellow & Red Cards": (0, 1),
    "Red Cards": (0, 0.2),
}

PHASE_METRIC_RANGES: Dict[str, Tuple[float, float]] = {
    "Blocked Shots": (0, 0.5),
    "Tackles Won": (0, 1.5),
    "Big Chances Missed": (0, 1),
    "Goals Conceded": (0, 2),
    "Long Balls Won": (0, 2),
    "Successful Crosses (%)": (0, 100),
    "Last Man Tackle": (0, 0.3),
    "Accurate Passes (%)": (0, 100),
    "Aerials Won (%)": (0, 100),
    "Fouls": (0, 2),
    "Hit Woodwork": (0, 0.15),
    "Total Duels": (0, 9),
    "Accurate Passes": (0, 50),
    "Error Lead To Goal": (0, 0.25),
    "Error Lead To Shot": (0, 0.4),
    "Key Passes": (0, 2),
    "Penalties Missed": (0, 0.15),
    "Yellow Cards": (0, 0.4),
    "Duels Won": (0, 6.5),
    "Rating": (0, 10),
    "Shots Total": (0, 2.5),
    "Shots On Target (%)": (0, 100),
    "Expected Goals": (0, 0.6),
    "Expected Goals On Target": (0, 0.4),
    "Shooting Performance": (-0.4, 0.4),
    "Shot Quality (%)": (0, 40),
    "On-Target Shot Quality (%)": (0, 100),
    "Goal Conversion (%)": (0, 40),
    "On-Target to Goal Conversion (%)": (0, 40),
    "Assist Efficiency (%)": (0, 25),
    "Dribble Accuracy (%)": (0, 75),
    "Total Crosses": (0, 3),
    "Passes": (0, 50),
    "Offsides": (0, 0.3),
    "Aerials Lost": (0, 4),
    "Penalties Committed": (0, 0.15),
    "Possession Lost": (0, 20),
    "Long Balls": (0, 4),
    "Aerials Won": (0, 4),
    "Clearances": (0, 1),
    "Man Of Match": (0, 0.15),
    "Match Count": (0, 35),
    "Ball Recovery": (0, 3),
    "Red Cards": (0, 0.2),
    "Accurate Crosses": (0, 1.5),
    "Goals": (0, 0.4),
    "Offsides Provoked": (0, 0.5),
    "Aerials": (0, 5),
    "Saves": (0, 4),
    "Touches": (0, 50),
    "Assists": (0, 0.3),
    "Minutes Played": (0, 90),
    "Dribble Attempts": (0, 2),
    "Tackles": (0, 3),
    "Turn Over": (0, 3),
    "Fouls Drawn": (0, 2),
    "Big Chances Created": (0, 0.75),
    "Long Balls Won (%)": (0, 100),
    "Penalties Scored": (0, 0.15),
    "Penalties Won": (0, 0.1),
    "Duels Lost": (0, 6),
    "Penalties Saved": (0, 0.5),
    "Saves Insidebox": (0, 4),
    "Shots Off Target": (0, 2.5),
    "Good High Claim": (0, 1.5),
    "Dispossessed": (0, 5),
    "Shots On Target": (0, 1.25),
    "Through Balls Won": (0, 0.25),
    "Duels Won (%)": (0, 100),
    "Punches": (0, 0.75),
    "Successful Dribbles": (0, 2),
    "Tackles Won (%)": (0, 100),
    "Interceptions": (0, 2),
    "Yellow & Red Cards": (0, 1),
    "Backward Passes": (0, 10),
    "Captain": (0, 0.5),
    "Own Goals": (0, 0.2),
    "Dribbled Past": (0, 2),
    "Clearance Offline": (0, 0.05),
    "Through Balls": (0, 0.5),
    "Passes In Final Third": (0, 6),
}

CONCERN_RISK_THRESHOLD = 0.33
WATCH_RISK_THRESHOLD = 0.66

CATEGORY_PERSPECTIVE_METRICS: Dict[str, List[str]] = {
    "Contribution & Impact": [
        "Minutes Played",
        "Penalties Won",
        "Touches",
        "Big Chances Created",
        "Dribble Attempts",
        "Successful Dribbles",
        "Dribble Accuracy (%)",
        "Man Of Match",
        "Rating",
        "Captain",
        "Fouls Drawn",
        "Offsides Provoked",
    ],
    "Shooting & Finishing": [
        "Shots Total",
        "Shots On Target",
        "Shots On Target (%)",
        "Expected Goals",
        "Expected Goals On Target",
        "Shooting Performance",
        "Shot Quality (%)",
        "On-Target Shot Quality (%)",
        "Goal Conversion (%)",
        "On-Target to Goal Conversion (%)",
        "Goals",
        "Hit Woodwork",
        "Penalties Scored",
    ],
    "Passing & Distribution": [
        "Assists",
        "Assist Efficiency (%)",
        "Long Balls",
        "Long Balls Won",
        "Long Balls Won (%)",
        "Total Crosses",
        "Accurate Crosses",
        "Successful Crosses (%)",
        "Passes",
        "Accurate Passes",
        "Accurate Passes (%)",
        "Backward Passes",
        "Key Passes",
        "Passes In Final Third",
        "Through Balls",
        "Through Balls Won",
    ],
    "Defending": [
        "Interceptions",
        "Tackles",
        "Tackles Won",
        "Tackles Won (%)",
        "Ball Recovery",
        "Duels Won",
        "Duels Won (%)",
        "Total Duels",
        "Aerials",
        "Aerials Won",
        "Aerials Won (%)",
        "Clearances",
        "Blocked Shots",
        "Shots Blocked",
        "Last Man Tackle",
        "Clearance Offline",
    ],
    "Goalkeeping": [
        "Saves",
        "Saves Insidebox",
        "Penalties Saved",
        "Punches",
        "Good High Claim",
        "Goalkeeper Goals Conceded",
        "Goals Conceded",
        "Long Balls",
        "Long Balls Won",
        "Long Balls Won (%)",
        "Accurate Passes",
        "Accurate Passes (%)",
        "Possession Lost",
    ],
    "Errors & Discipline": [
        "Goals Conceded",
        "Penalties Committed",
        "Penalties Missed",
        "Shots Off Target",
        "Big Chances Missed",
        "Aerials Lost",
        "Duels Lost",
        "Fouls",
        "Dispossessed",
        "Dribbled Past",
        "Turn Over",
        "Possession Lost",
        "Offsides",
        "Own Goals",
        "Error Lead To Goal",
        "Error Lead To Shot",
        "Yellow Cards",
        "Yellow & Red Cards",
        "Red Cards",
    ],
}

PHASE_FIT_METRICS: Dict[str, List[str]] = {
    "Build-up": [
        "Passes",
        "Accurate Passes",
        "Accurate Passes (%)",
        "Backward Passes",
        "Touches",
        "Possession Lost",
        "Turn Over",
    ],
    "Progression": [
        "Passes In Final Third",
        "Through Balls",
        "Through Balls Won",
        "Long Balls",
        "Long Balls Won",
        "Long Balls Won (%)",
        "Dribble Attempts",
        "Successful Dribbles",
        "Dribble Accuracy (%)",
        "Fouls Drawn",
    ],
    "Final Third": [
        "Assists",
        "Assist Efficiency (%)",
        "Key Passes",
        "Big Chances Created",
        "Total Crosses",
        "Accurate Crosses",
        "Successful Crosses (%)",
        "Shots Total",
        "Shots On Target",
        "Shot Quality (%)",
        "On-Target Shot Quality (%)",
        "Goal Conversion (%)",
        "On-Target to Goal Conversion (%)",
        "Goals",
    ],
    "High Block": [
        "Tackles",
        "Tackles Won",
        "Tackles Won (%)",
        "Interceptions",
        "Ball Recovery",
        "Fouls",
        "Dribbled Past",
        "Duels Won",
        "Duels Lost",
    ],
    "Mid Block": [
        "Interceptions",
        "Ball Recovery",
        "Duels Won",
        "Duels Won (%)",
        "Total Duels",
        "Tackles",
        "Tackles Won",
        "Clearances",
    ],
    "Low Block": [
        "Clearances",
        "Blocked Shots",
        "Shots Blocked",
        "Aerials",
        "Aerials Won",
        "Aerials Won (%)",
        "Last Man Tackle",
        "Clearance Offline",
        "Error Lead To Shot",
        "Error Lead To Goal",
    ],
}

GK_PHASE_FIT_METRICS: Dict[str, List[str]] = {
    "Build-up": [
        "Passes",
        "Accurate Passes",
        "Accurate Passes (%)",
        "Backward Passes",
        "Touches",
        "Long Balls",
        "Long Balls Won",
        "Long Balls Won (%)",
        "Possession Lost",
        "Turn Over",
    ],
    "Low Block": [
        "Saves",
        "Saves Insidebox",
        "Penalties Saved",
        "Punches",
        "Good High Claim",
        "Goalkeeper Goals Conceded",
        "Goals Conceded",
        "Error Lead To Shot",
        "Error Lead To Goal",
    ],
}


def _role_short(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    upper = raw.upper()
    if upper in ROLE_SHORT_TO_LONG:
        return upper
    return ROLE_LONG_TO_SHORT.get(raw.lower())


def _normalized_position_counts(value: Any) -> Dict[str, int]:
    if not isinstance(value, dict):
        return {}
    counts: Dict[str, int] = {}
    for raw_role, raw_count in value.items():
        short = _role_short(raw_role)
        if not short:
            continue
        try:
            count = int(float(raw_count))
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts[short] = counts.get(short, 0) + count
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _is_goalkeeper_card(player_card: Dict[str, Any]) -> bool:
    counts = _normalized_position_counts(
        (player_card or {}).get("position_counts") or (player_card or {}).get("positionCounts")
    )
    raw_roles: List[Any] = list(counts.keys())
    roles_value = (player_card or {}).get("roles")
    if isinstance(roles_value, list):
        raw_roles.extend(roles_value)
    raw_roles.extend(
        [
            (player_card or {}).get("primary_position_code"),
            (player_card or {}).get("role"),
            (player_card or {}).get("position_name"),
            (player_card or {}).get("position"),
        ]
    )
    return any(_role_short(role) == "GK" for role in raw_roles)


def _top_position_roles(player_card: Dict[str, Any], limit: int = 2) -> List[str]:
    counts = _normalized_position_counts(
        (player_card or {}).get("position_counts") or (player_card or {}).get("positionCounts")
    )
    if counts:
        return list(counts.keys())[:limit]

    raw_roles: List[Any] = []
    raw_roles.extend(
        [
            (player_card or {}).get("primary_position_code"),
            (player_card or {}).get("primaryPositionCode"),
            (player_card or {}).get("position_name"),
            (player_card or {}).get("position"),
            (player_card or {}).get("role"),
        ]
    )
    roles_value = (player_card or {}).get("roles")
    if isinstance(roles_value, list):
        raw_roles.extend(roles_value)
    mapped: List[str] = []
    for role in raw_roles:
        short = _role_short(role)
        if short and short not in mapped:
            mapped.append(short)
        if len(mapped) >= limit:
            break
    return mapped


def _required_phase_names(player_card: Dict[str, Any]) -> List[str]:
    if _is_goalkeeper_card(player_card or {}):
        return GOALKEEPER_PHASES
    return OUTFIELD_PHASES


def _phase_role_family(player_card: Dict[str, Any]) -> str:
    if _is_goalkeeper_card(player_card or {}):
        return "goalkeeper"
    top_roles = _top_position_roles(player_card or {}, 2)
    primary_role = top_roles[0] if top_roles else None
    if primary_role in ATTACK_LINE_PHASE_ROLES:
        return "front"
    if primary_role in CENTER_LINE_PHASE_ROLES:
        return "center"
    if primary_role in BACK_LINE_PHASE_ROLES:
        return "back"
    return "outfield"


def _taxonomy_key_for_role(role: str) -> Optional[str]:
    if role == "GK":
        return "GK"
    if role in WIDE_PHASE_ROLES:
        return "WIDE"
    if role in FULLBACK_PHASE_ROLES:
        return "FB"
    if role in {"CF", "CAM", "CM", "CDM", "CB"}:
        return role
    return None


def _phase_taxonomy_roles(player_card: Dict[str, Any]) -> List[Tuple[str, float]]:
    counts = _normalized_position_counts(
        (player_card or {}).get("position_counts") or (player_card or {}).get("positionCounts")
    )
    if counts:
        ordered = list(counts.items())[:2]
        total_all = sum(counts.values()) or 0
        if len(ordered) == 1 or total_all <= 0:
            return [(ordered[0][0], 100.0)] if ordered else []
        first_role, first_count = ordered[0]
        second_role, second_count = ordered[1]
        first_pct = (first_count / total_all) * 100
        second_pct = (second_count / total_all) * 100
        selected = [(first_role, first_count)]
        if first_pct - second_pct <= 20:
            selected.append((second_role, second_count))
        selected_total = sum(count for _, count in selected) or 1
        return [(role, (count / selected_total) * 100) for role, count in selected]

    roles = _top_position_roles(player_card or {}, 2)
    return [(roles[0], 100.0)] if roles else []


PHASE_MINIMUM_SUPPORT_COVERAGE = 0.6
PHASE_DISTRIBUTION_EXPONENT = 1.5
PHASE_DISTRIBUTION_MIN_SIGNALS = 2
PHASE_PRIMARY_METRICS = {
    "Traditional Goalkeeper": ("Passes", "Touches"),
    "Long-Distribution Goalkeeper": ("Long Balls", "Long Balls Won (%)"),
    "Playmaking Goalkeeper": ("Passes", "Accurate Passes (%)", "Touches"),
    "Defense-Pinning Forward": ("Total Duels", "Fouls Drawn"),
    "Depth-Running Forward": ("Touches", "Fouls Drawn", "Shots On Target"),
    "Safe-Passing Full-Back": ("Accurate Passes (%)", "Possession Lost"),
    "Safe Playmaking Center-Back": ("Passes", "Accurate Passes (%)"),
    "First-Pass Player": ("Passes", "Accurate Passes (%)"),
    "First-Pass Specialist": ("Accurate Passes (%)", "Turn Over"),
    "Defensive Link Player": ("Touches", "Backward Passes"),
    "Between-Lines Connector": ("Passes", "Accurate Passes (%)", "Touches"),
    "Width-Holding Winger": ("Touches", "Total Crosses"),
    "Link-Up Winger": ("Passes", "Accurate Passes (%)"),
    "Combination Winger": ("Passes", "Accurate Passes (%)"),
    "Combination Midfielder": ("Passes", "Accurate Passes (%)"),
    "Combination Full-Back": ("Passes", "Accurate Passes (%)"),
    "Distributing Center-Back": ("Passes", "Accurate Passes (%)", "Touches"),
    "Final-Third Switcher": ("Long Balls Won (%)", "Long Balls"),
    "Wide Line-Breaking Passer": ("Passes In Final Third", "Accurate Passes (%)"),
    "Vertical Passer": ("Passes In Final Third", "Accurate Passes (%)"),
    "Vertical Playmaker": ("Passes In Final Third", "Accurate Passes (%)"),
    "Vertical-Passing Center-Back": ("Passes In Final Third", "Key Passes"),
    "Passing-Lane Blocker": ("Interceptions", "Ball Recovery"),
    "Central Passing-Lane Blocker": ("Interceptions", "Ball Recovery"),
    "High-Block Passing-Lane Blocker": ("Interceptions", "Ball Recovery"),
    "Wide Passing-Lane Blocker": ("Interceptions", "Ball Recovery"),
    "Wide Mid-Block Passing-Lane Blocker": ("Interceptions", "Ball Recovery"),
    "Low-Block Passing-Lane Blocker": ("Interceptions", "Clearances"),
    "Holding-Midfield Blocker": ("Interceptions", "Dribbled Past"),
    "Front-Line Presser": ("Tackles Won", "Total Duels"),
    "Central Front-Line Presser": ("Tackles Won", "Total Duels"),
    "Full-Back Presser": ("Tackles", "Tackles Won"),
    "High-Pressing Full-Back": ("Tackles", "Tackles Won"),
    "Pivot-and-Center-Back Presser": ("Tackles Won", "Total Duels"),
    "Central Presser": ("Tackles Won", "Total Duels"),
    "Press Trigger": ("Tackles Won", "Fouls"),
    "Forward Mid-Block Presser": ("Tackles Won", "Ball Recovery"),
    "Central Mid-Block Presser": ("Tackles", "Tackles Won", "Duels Won"),
    "Wide Mid-Block Presser": ("Tackles", "Tackles Won", "Duels Won"),
    "Full-Back Mid-Block Presser": ("Tackles", "Tackles Won", "Duels Won"),
    "Low-Block Presser": ("Tackles Won", "Dribbled Past"),
    "Second-Ball Collector": ("Ball Recovery", "Aerials Won"),
    "Mid-Block Second-Ball Collector": ("Ball Recovery", "Duels Won"),
    "High-Line Center-Back": ("Interceptions", "Ball Recovery"),
    "Depth Defender": ("Last Man Tackle", "Clearances"),
    "Through-Ball Defender": ("Interceptions", "Ball Recovery"),
    "Box Defender": ("Clearances", "Blocked Shots"),
    "Full-Back Covering Center-Back": ("Tackles Won", "Dribbled Past"),
    "Depth Runner": ("Shots On Target", "Fouls Drawn"),
    "Second Forward": ("Goals", "Shot Quality (%)"),
    "Box-Arriving Midfielder": ("Goals", "Shot Quality (%)"),
    "Shooting Threat": ("Shots Total", "Shots On Target (%)"),
    "Shot-Stopping Goalkeeper": ("Saves", "Saves Insidebox"),
}
# These inputs are useful only with verified coverage; other signals follow the report's existing rules.
PHASE_COVERAGE_SENSITIVE_METRICS = {
    "Through Balls": None,
    "Through Balls Won": None,
    "Expected Goals": None,
    "Expected Goals On Target": None,
    "Shot Quality (%)": 5,
    "On-Target Shot Quality (%)": 5,
}


def _phase_support_coverage(metadata: Dict[str, Any]) -> Dict[str, Optional[float]]:
    evidence = metadata.get("_rate_inputs")
    matches = numeric(metadata.get("match_count", metadata.get("Match Count")))
    if (not matches or matches <= 0 or not isinstance(evidence, dict)
            or evidence.get("version") != RATE_EVIDENCE_VERSION):
        return {}

    accepted = {}
    for metric, minimum_attempts in PHASE_COVERAGE_SENSITIVE_METRICS.items():
        key = rate_metric_key(metric)
        pooled_value = None
        if minimum_attempts is not None:
            rate = evidence.get("rates", {}).get(key) or {}
            pooled_value = rate_value(key, rate)
            if pooled_value is None or (numeric(rate.get("denominator")) or 0) < minimum_attempts:
                continue
            covered = numeric(rate.get("coverage")) or 0
        else:
            count = evidence.get("counts", {}).get(key) or {}
            covered = numeric(count.get("covered")) or 0
            if metric in {"Through Balls", "Through Balls Won"}:
                value = numeric(metadata.get(key, _metric_value_from_metadata(metadata, metric)))
                total = numeric(count.get("sum"))
                if value is not None and total is not None and value > 0 and math.isclose(
                    value * matches, total, abs_tol=0.00005 * matches
                ):
                    covered = matches
        if covered / matches >= PHASE_MINIMUM_SUPPORT_COVERAGE:
            accepted[metric] = pooled_value
    return accepted


def _metric_context_value(
    metric_docs: List[Dict[str, Any]], metric_name: str, *, nonzero: bool = True
) -> Optional[Any]:
    selected: Optional[Any] = _derived_metric_value(metric_name, metric_docs)
    if selected not in (None, "") and valid_metric(metric_name, selected, nonzero=nonzero):
        return selected
    for doc in metric_docs or []:
        selected = _metric_value_from_metadata(doc.get("metadata") or {}, metric_name)
        if selected not in (None, "") and valid_metric(metric_name, selected, nonzero=nonzero):
            return selected
    return None


def _phase_metric_value(
    metric_docs: List[Dict[str, Any]], metric_name: str, *, nonzero: bool = True
) -> Optional[Any]:
    if metric_name in PHASE_COVERAGE_SENSITIVE_METRICS:
        for doc in metric_docs:
            covered = (doc.get("metadata") or {}).get("_phase_covered_support")
            if covered is None:
                # Archived snapshots do not have source coverage attached.
                return _metric_context_value(metric_docs, metric_name, nonzero=nonzero)
            if metric_name not in covered:
                continue
            value = covered[metric_name]
            if value is None:
                value = _metric_context_value([doc], metric_name, nonzero=nonzero)
            if valid_metric(metric_name, value, nonzero=nonzero):
                return value
        return None
    return _metric_context_value(metric_docs, metric_name, nonzero=nonzero)


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, value))


def _metric_signal_strength(
    metric_docs: List[Dict[str, Any]], metric_name: str, *, lower_is_better: bool = False
) -> Optional[float]:
    value = _to_float(_phase_metric_value(metric_docs, metric_name, nonzero=not lower_is_better))
    metric_range = PHASE_METRIC_RANGES.get(metric_name) or NEGATIVE_METRIC_RANGES.get(metric_name)
    if value is None or not metric_range:
        return None

    minimum, maximum = metric_range
    if maximum <= minimum:
        return None
    normalized = _clamp((value - minimum) / (maximum - minimum))
    if lower_is_better or metric_name in NEGATIVE_METRIC_RANGES:
        normalized = 1 - normalized
    return normalized


def _phase_category_score(category: Dict[str, Any], metric_docs: List[Dict[str, Any]]) -> float:
    metrics = category.get("metrics") or []
    combined_metric_max = category.get("combined_metric_max")
    if combined_metric_max:
        values = [
            _to_float(_metric_context_value(metric_docs, metric, nonzero=False))
            for metric in metrics
        ]
        observed = [value for value in values if value is not None]
        return 0.25 + _clamp(sum(observed) / combined_metric_max) if observed else 1.0

    primary_metrics = PHASE_PRIMARY_METRICS.get(category["name"], ())
    primary: List[float] = []
    supporting: List[float] = []
    for metric in metrics:
        strength = _metric_signal_strength(
            metric_docs, metric, lower_is_better=category.get("lower_is_better", False)
        )
        if strength is not None:
            (primary if metric in primary_metrics else supporting).append(strength)
    strongest_supporting = sorted(supporting, reverse=True)[:5]
    if not primary:
        return 0.25 + sum(strongest_supporting) / len(strongest_supporting) if strongest_supporting else 1.0
    primary_mean = sum(primary) / len(primary)
    if not strongest_supporting:
        return 0.25 + primary_mean
    supporting_mean = sum(strongest_supporting) / len(strongest_supporting)
    return 0.25 + 0.75 * primary_mean + 0.25 * supporting_mean


def _normalize_phase_distribution_items(
    items: List[Dict[str, Any]], *, round_by_remainder: bool = False
) -> List[Dict[str, Any]]:
    merged_items: Dict[str, Dict[str, Any]] = {}
    for item in items:
        category_name = str(item.get("category") or "")
        if not category_name:
            continue
        existing = merged_items.get(category_name)
        if not existing:
            merged_items[category_name] = {
                **item,
                "source_roles": [item.get("source_role")],
                "metrics": list(item.get("metrics") or []),
                "available_metrics": list(item.get("available_metrics") or []),
            }
            continue

        existing["percentage"] = float(existing.get("percentage") or 0) + float(item.get("percentage") or 0)
        existing["score"] = max(float(existing.get("score") or 0), float(item.get("score") or 0))
        source_role = item.get("source_role")
        if source_role and source_role not in existing["source_roles"]:
            existing["source_roles"].append(source_role)
        for metric in item.get("metrics") or []:
            if metric not in existing["metrics"]:
                existing["metrics"].append(metric)
        for metric_value in item.get("available_metrics") or []:
            if metric_value not in existing["available_metrics"]:
                existing["available_metrics"].append(metric_value)
        existing["source_role"] = "/".join(str(role) for role in existing["source_roles"] if role)

    items = list(merged_items.values())
    total = sum(float(item["percentage"]) for item in items) or 1.0
    if round_by_remainder and items:
        exact = [float(item["percentage"]) / total * 100 for item in items]
        whole = [math.floor(value) for value in exact]
        # Assign the leftover points without letting the last item jump ahead of a higher score.
        remainder_order = sorted(range(len(items)), key=lambda i: exact[i] - whole[i], reverse=True)
        for i in remainder_order[:100 - sum(whole)]:
            whole[i] += 1
        return [{**item, "percentage": value} for item, value in zip(items, whole)]

    normalized: List[Dict[str, Any]] = []
    rounded_total = 0
    for index, item in enumerate(items):
        if index == len(items) - 1:
            percentage = max(0, 100 - rounded_total)
        else:
            percentage = int(round((float(item["percentage"]) / total) * 100))
            rounded_total += percentage
        normalized.append({**item, "percentage": percentage})
    return normalized


def _phase_taxonomy_distribution_for_role(
    role: str,
    metric_docs: List[Dict[str, Any]],
    phase: str,
    *,
    legacy_categories: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    taxonomy_key = _taxonomy_key_for_role(role)
    categories = (PHASE_ROLE_TAXONOMY.get(taxonomy_key or "") or {}).get(phase, [])
    if legacy_categories and taxonomy_key:
        categories = [legacy_categories.get((taxonomy_key, category["name"]), category) for category in categories]
        archived_build_up_role = legacy_categories.get((taxonomy_key, phase))
        if archived_build_up_role:
            categories = [*categories[:1], archived_build_up_role, *categories[1:]]
    if not categories:
        return []

    items: List[Dict[str, Any]] = []
    scores = [_phase_category_score(category, metric_docs) for category in categories]
    for category, score in zip(categories, scores):
        metrics = category.get("metrics") or []
        primary = PHASE_PRIMARY_METRICS.get(category["name"], ())
        metrics = sorted(metrics, key=lambda metric: primary.index(metric) if metric in primary else len(primary))
        available_metrics: List[str] = []
        for metric in metrics:
            value = _phase_metric_value(metric_docs, metric)
            if value not in (None, ""):
                available_metrics.append(f"{metric}={value}")
        items.append(
            {
                "source_role": role,
                "category": category["name"],
                "score": round(score, 3),
                "description": category["description"],
                "metrics": metrics,
                "available_metrics": available_metrics[:5],
            }
        )
    calibrated = (
        PHASE_DISTRIBUTION_EXPONENT != 1.0
        and min(scores) < max(scores)
        and all(len(item["available_metrics"]) >= PHASE_DISTRIBUTION_MIN_SIGNALS for item in items)
    )
    if calibrated:
        scores = [score ** PHASE_DISTRIBUTION_EXPONENT for score in scores]
    score_total = sum(scores) or float(len(categories)) or 1.0
    for item, score in zip(items, scores):
        item["percentage"] = score / score_total
    return _normalize_phase_distribution_items(items, round_by_remainder=calibrated)


def _phase_taxonomy_distribution_sets(
    player_card: Dict[str, Any],
    metric_docs: List[Dict[str, Any]],
    phase: str,
    *,
    legacy_categories: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    selected_roles = _phase_taxonomy_roles(player_card or {})
    sets: List[Dict[str, Any]] = []
    seen_taxonomy_keys: set[str] = set()
    for role, _role_weight in selected_roles:
        taxonomy_key = _taxonomy_key_for_role(role)
        if not taxonomy_key or taxonomy_key in seen_taxonomy_keys:
            continue
        distribution = _phase_taxonomy_distribution_for_role(
            role, metric_docs, phase, legacy_categories=legacy_categories
        )
        if distribution:
            sets.append({"role": role, "items": distribution})
            seen_taxonomy_keys.add(taxonomy_key)
    return sets


def with_scouting_phase_evidence(
    snapshot: Dict[str, Any] | None,
    *,
    phase_metric_docs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any] | None:
    """Attach evidence to a saved report without querying or regenerating it."""
    if not isinstance(snapshot, dict) or "phase_evidence" in snapshot:
        return snapshot
    card = snapshot.get("player_card")
    documents = snapshot.get("metrics_docs")
    if not isinstance(card, dict) or not isinstance(documents, list):
        return snapshot
    docs = phase_metric_docs if phase_metric_docs is not None else [
        doc for doc in documents if isinstance(doc, dict)
    ]
    if not docs:
        return snapshot
    report_text = str(snapshot.get("report_text") or "").casefold()
    legacy_categories = {
        (family, current): category
        for (family, current), (turkish_label, category) in LEGACY_PHASE_CATEGORIES.items()
        if category["name"].casefold() in report_text or turkish_label.casefold() in report_text
    }
    # These former labels may still appear under another position in the same report.
    for family, current in (
        ("WIDE", "Wide Mid-Block Passing-Lane Blocker"),
        ("WIDE", "Box Support Winger"),
        ("CM", "Central Front-Line Presser"),
        ("CM", "Central Mid-Block Presser"),
        ("CM", "Transition Connector"),
        ("CDM", "Central Mid-Block Presser"),
        ("CDM", "Mid-Block Second-Ball Collector"),
        ("FB", "Full-Back Mid-Block Presser"),
    ):
        if current.casefold() in report_text:
            legacy_categories.pop((family, current), None)
    # Use the old role for the area in front of the box to identify archived low-block sets.
    for family in ("CM", "CDM"):
        if (family, "Low-Block Passing-Lane Blocker") not in legacy_categories:
            legacy_categories.pop((family, "Low-Block Presser"), None)
            legacy_categories.pop((family, "Counter Initiator"), None)
    if not any(("FB", current) in legacy_categories for current in ("Low-Block Presser", "Counter Initiator")):
        legacy_categories.pop(("FB", "Low-Block Passing-Lane Blocker"), None)

    value_cache: Dict[str, float | None] = {}
    phase_evidence: Dict[str, List[Dict[str, Any]]] = {}
    for phase in _required_phase_names(card):
        views: List[Dict[str, Any]] = []
        for view in _phase_taxonomy_distribution_sets(
            card, docs, phase, legacy_categories=legacy_categories
        ):
            categories = sorted(view["items"], key=lambda item: -item["percentage"])
            available = []
            for category in categories:
                signals = []
                for metric in category["metrics"]:
                    if metric in {"Match Count", "Minutes Played"}:
                        continue
                    if metric not in value_cache:
                        value_cache[metric] = numeric(_phase_metric_value(docs, metric))
                    value = value_cache[metric]
                    if value is not None:
                        signals.append((metric, value))
                available.append(iter(signals))

            metrics: List[Dict[str, Any]] = []
            seen: set[str] = set()
            while len(metrics) < 3:
                before = len(metrics)
                for category, signals in zip(categories, available):
                    signal = next((entry for entry in signals if _metric_key(entry[0]) not in seen), None)
                    if signal is None:
                        continue
                    metric, value = signal
                    seen.add(_metric_key(metric))
                    basis = "percentage" if is_percentage(metric) else "perMatch"
                    if metric == "Rating":
                        basis = "rating"
                    elif metric == "Shooting Performance":
                        basis = "coveredMatch"
                    metrics.append({"metric": metric, "value": value, "basis": basis, "category": category["category"]})
                    if len(metrics) == 3:
                        break
                if len(metrics) == before:
                    break
            if metrics:
                views.append({"role": view["role"], "metrics": metrics})
        if views:
            phase_evidence[phase] = views
    return {**snapshot, "phase_evidence": phase_evidence}


def _phase_taxonomy_distribution(
    player_card: Dict[str, Any],
    metric_docs: List[Dict[str, Any]],
    phase: str,
) -> List[Dict[str, Any]]:
    sets = _phase_taxonomy_distribution_sets(player_card, metric_docs, phase)
    merged: List[Dict[str, Any]] = []
    selected_roles = _phase_taxonomy_roles(player_card or {})
    role_weights = {role: weight for role, weight in selected_roles}
    for distribution_set in sets:
        role = str(distribution_set.get("role") or "")
        role_weight = float(role_weights.get(role) or 100.0)
        for item in distribution_set.get("items") or []:
            merged.append({**item, "percentage": float(item.get("percentage") or 0) * role_weight / 100.0})
    return _normalize_phase_distribution_items(merged)


def _normalized_position_names(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    names: List[str] = []
    for raw_role in value:
        short = _role_short(raw_role)
        if short and short not in names:
            names.append(short)
    return names


def _role_constraint_block(player_card: Dict[str, Any]) -> str:
    raw_roles: List[Any] = []
    position_counts = _normalized_position_counts(
        player_card.get("position_counts") or player_card.get("positionCounts")
    )
    raw_roles.extend(position_counts.keys())

    position_names = _normalized_position_names(
        player_card.get("position_names_seen") or player_card.get("positionNamesSeen")
    )
    raw_roles.extend(position_names)

    raw_roles.extend(
        value for value in (
            player_card.get("primary_position_code"),
            player_card.get("primaryPositionCode"),
        )
        if value
    )

    roles = player_card.get("roles")
    if isinstance(roles, list):
        raw_roles.extend(roles)
    elif roles:
        raw_roles.append(roles)
    raw_roles.extend(
        value for value in (
            player_card.get("position_name"),
            player_card.get("position"),
            player_card.get("role"),
        )
        if value
    )

    mapped = []
    for role in raw_roles:
        short = _role_short(role)
        if short and short not in mapped:
            mapped.append(short)

    if not mapped:
        return (
            "ROLE_CONSTRAINTS:\n"
            "- No reliable role was provided. Do not invent a new position; keep role recommendations generic and avoid naming a different position.\n"
        )

    primary = mapped[0]
    allowed_parts: List[str] = []
    forbidden_parts: List[str] = []
    for role in mapped:
        constraint = ROLE_USAGE_CONSTRAINTS.get(role, {})
        allowed = constraint.get("allowed", ROLE_SHORT_TO_LONG.get(role, role))
        forbidden = constraint.get("forbidden")
        if allowed and allowed not in allowed_parts:
            allowed_parts.append(allowed)
        if forbidden and forbidden not in forbidden_parts:
            forbidden_parts.append(forbidden)
    mapped_labels = ", ".join(f"{short} ({ROLE_SHORT_TO_LONG.get(short, short)})" for short in mapped)
    counts_label = ", ".join(f"{role}: {count}" for role, count in position_counts.items())

    lines = [
        "ROLE_CONSTRAINTS:",
        f"- Source roles mapped from the player data: {mapped_labels}.",
    ]
    if counts_label:
        lines.append(f"- Observed role distribution from position_counts, ordered by usage: {counts_label}.")
    lines.extend(
        [
            f"- Primary role for Role & Usage recommendations: {primary} ({ROLE_SHORT_TO_LONG.get(primary, primary)}), selected from the most frequent observed role when position_counts is available.",
            f"- Allowed recommendation space: {'; '.join(allowed_parts) or ROLE_SHORT_TO_LONG.get(primary, primary)}.",
            f"- Forbidden recommendation space: {'; '.join(forbidden_parts) or 'any unrelated role family'}.",
            "- In CONCLUSION / Role & Usage, every role, system, in-possession, and out-of-possession recommendation MUST stay inside the observed role set when position_counts exists.",
            "- If multiple observed roles exist, interpret the player as a multi-role profile weighted by the role distribution, with the most frequent role as the main reference.",
            "- If metrics suggest a different role family, ignore that temptation and explain how those metrics help the mapped observed role set instead.",
        ]
    )
    return "\n".join(lines)


def _metric_key(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


NEGATIVE_METRIC_BY_KEY = {_metric_key(metric): metric for metric in NEGATIVE_METRIC_RANGES}


def _num(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number == number else None
    raw = str(value).strip().replace("%", "").replace(",", ".")
    if not raw:
        return None
    try:
        number = float(raw)
    except ValueError:
        return None
    return number if number == number else None


def _iter_negative_metric_values(metadata: Dict[str, Any]) -> List[Tuple[str, float]]:
    values: Dict[str, float] = {}
    meta = metadata or {}

    for raw_metric, raw_value in meta.items():
        metric = NEGATIVE_METRIC_BY_KEY.get(_metric_key(raw_metric))
        if not metric:
            continue
        value = _num(raw_value)
        if value is not None:
            values[metric] = value

    for container_key in ("stats", "statistics", "metrics"):
        raw_stats = meta.get(container_key)
        if not isinstance(raw_stats, list):
            continue
        for stat in raw_stats:
            if not isinstance(stat, dict):
                continue
            metric = NEGATIVE_METRIC_BY_KEY.get(
                _metric_key(stat.get("metric") or stat.get("stat") or stat.get("label") or stat.get("name"))
            )
            if not metric:
                continue
            value = _num(stat.get("value") or stat.get("amount") or stat.get("score"))
            if value is not None:
                values[metric] = value

    return sorted(values.items())


def _build_metric_significance_block(metric_docs: List[Dict[str, Any]]) -> str:
    strongest_values: Dict[str, float] = {}
    for doc in metric_docs or []:
        for metric, value in _iter_negative_metric_values(doc.get("metadata") or {}):
            previous = strongest_values.get(metric)
            if previous is None or value > previous:
                strongest_values[metric] = value

    if not strongest_values:
        return "\nMETRIC_SIGNIFICANCE_GUIDE:\nNo normalized risk metrics available."

    concern_lines: List[str] = []
    low_risk_lines: List[str] = []

    for metric, value in sorted(strongest_values.items()):
        min_value, max_value = NEGATIVE_METRIC_RANGES[metric]
        if max_value <= min_value:
            continue
        risk = max(0.0, min(1.0, (value - min_value) / (max_value - min_value)))
        line = f"- {metric}: value={value:g}, risk={risk:.2f}"
        if risk >= CONCERN_RISK_THRESHOLD:
            severity = "problem" if risk >= WATCH_RISK_THRESHOLD else "watch"
            concern_lines.append(f"{line}, concern_level={severity}")
        else:
            low_risk_lines.append(f"{line}, concern_level=low")

    lines = [
        "\nMETRIC_SIGNIFICANCE_GUIDE:",
        "For negative/risk metrics, risk is normalized as (value - min) / (max - min).",
        "Only use CONCERN_CANDIDATES as direct weaknesses. Do not cite LOW_RISK_NEGATIVES as weaknesses.",
        "If a low-risk negative metric is mentioned in PLAYER STATS, keep it factual or positive-neutral; do not frame it as a concern.",
        "CONCERN_CANDIDATES:",
    ]
    lines.extend(concern_lines or ["- None"])
    lines.append("LOW_RISK_NEGATIVES:")
    lines.extend(low_risk_lines or ["- None"])
    return "\n".join(lines)


def _metric_value_from_metadata(metadata: Dict[str, Any], metric_name: str) -> Optional[Any]:
    if not isinstance(metadata, dict):
        return None

    target_key = _metric_key(metric_name)
    for raw_metric, raw_value in metadata.items():
        if _metric_key(raw_metric) == target_key:
            return raw_value

    for container_key in ("stats", "statistics", "metrics"):
        raw_stats = metadata.get(container_key)
        if not isinstance(raw_stats, list):
            continue
        for stat in raw_stats:
            if not isinstance(stat, dict):
                continue
            raw_name = stat.get("metric") or stat.get("stat") or stat.get("label") or stat.get("name")
            if _metric_key(raw_name) != target_key:
                continue
            for key in ("value", "amount", "score"):
                if stat.get(key) is not None:
                    return stat[key]
            return None

    return None


def _to_float(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, str):
            value = value.replace("%", "").strip()
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _derived_metric_value(metric_name: str, metric_docs: List[Dict[str, Any]]) -> Optional[float]:
    dependencies = {
        "Shot Quality (%)": ("Expected Goals", "Shots Total"),
        "On-Target Shot Quality (%)": ("Expected Goals On Target", "Shots On Target"),
        "Goal Conversion (%)": ("Goals", "Shots Total"),
        "On-Target to Goal Conversion (%)": ("Goals", "Shots On Target"),
        "Assist Efficiency (%)": ("Assists", "Key Passes"),
        "Dribble Accuracy (%)": ("Successful Dribbles", "Dribble Attempts"),
    }
    if metric_name not in dependencies:
        return None

    numerator_metric, denominator_metric = dependencies[metric_name]
    # Both components must come from the same document snapshot.
    for doc in metric_docs or []:
        metadata = doc.get("metadata") or {}
        numerator = _to_float(_metric_value_from_metadata(metadata, numerator_metric))
        denominator = _to_float(_metric_value_from_metadata(metadata, denominator_metric))
        value = percentage(numerator, denominator)
        if value is not None:
            return round(value, 2)
    return None


DERIVED_EFFICIENCY_METRICS: Dict[str, str] = {
    "Shot Quality (%)": "chance quality per shot attempt",
    "On-Target Shot Quality (%)": "danger level of shots that hit the target",
    "Goal Conversion (%)": "finishing conversion from all shot attempts",
    "On-Target to Goal Conversion (%)": "finishing conversion from shots on target",
    "Assist Efficiency (%)": "assist return from key-pass volume",
    "Dribble Accuracy (%)": "take-on reliability from dribble attempts",
}


def _build_derived_efficiency_context(metric_docs: List[Dict[str, Any]]) -> str:
    values: List[str] = []
    for metric, meaning in DERIVED_EFFICIENCY_METRICS.items():
        selected = _derived_metric_value(metric, metric_docs)
        if selected is None:
            for doc in metric_docs or []:
                selected = _to_float(_metric_value_from_metadata(doc.get("metadata") or {}, metric))
                if selected is not None:
                    break
        if selected is not None and valid_metric(metric, selected, nonzero=True):
            values.append(f"- {metric}: value={selected:g}, meaning={meaning}")

    lines = [
        "\nDERIVED_EFFICIENCY_CONTEXT:",
        "Use these derived percentage metrics as interpretation signals wherever tactically relevant, including PLAYER STATS, ABSTRACT, Role & Usage, Strengths, Weaknesses & Concerns, Match Phases, and category perspectives.",
        "Do not force every metric into every section. Use the signal only when it sharpens the scouting point.",
        "Treat these as percentage metrics where higher is generally better. Avoid raw formula explanations in the report text.",
        "Available derived efficiency metrics:",
    ]
    lines.extend(values or ["- None"])
    return "\n".join(lines)


def _build_category_metric_context(player_card: Dict[str, Any], metric_docs: List[Dict[str, Any]]) -> str:
    category_values: Dict[str, List[str]] = {}
    position_counts = _normalized_position_counts(
        (player_card or {}).get("position_counts") or (player_card or {}).get("positionCounts")
    )
    if position_counts:
        total = sum(position_counts.values())
        values = []
        for role, count in position_counts.items():
            percent = round((count / total) * 100) if total else 0
            values.append(f"{role}={count} appearances / {percent}%")
        category_values["Pitch Map"] = values

    for category, metrics in CATEGORY_PERSPECTIVE_METRICS.items():
        values: List[str] = []
        for metric in metrics:
            selected: Optional[Any] = _derived_metric_value(metric, metric_docs)
            for doc in metric_docs or []:
                if selected not in (None, ""):
                    break
                selected = _metric_value_from_metadata(doc.get("metadata") or {}, metric)
                if selected not in (None, ""):
                    break
            if selected not in (None, "") and valid_metric(metric, selected, nonzero=True):
                values.append(f"{metric}={selected}")
        if values:
            category_values[category] = values

    lines = [
        "\nCATEGORY_METRIC_CONTEXT:",
        "Use this block to write CATEGORY PERSPECTIVES. Each listed category maps to one report metric page in the UI.",
        f"REQUIRED_CATEGORY_PERSPECTIVES: {', '.join(category_values.keys()) if category_values else 'None'}.",
        "You must output exactly one CATEGORY PERSPECTIVES bullet for every category in REQUIRED_CATEGORY_PERSPECTIVES. Missing any required category is invalid.",
        "Do not repeat the raw metric names or values in the perspective text; use them only to reason.",
        "Write a deeper scouting interpretation: first frame the general profile, then add one sharp, confident takeaway.",
        "For Pitch Map, interpret the player's observed zones and role relationships. Do not mention raw role counts, percentages, or phrases such as all matches / 100%. Use the distribution only as background reasoning.",
        "For Pitch Map, if multiple connected positions exist, explain the player's ability to move between related zones; if the profile is role-specialized, describe the tactical meaning without quoting the percentage.",
        "For Errors & Discipline, lower values are generally better. Interpret it as a risk-control / discipline profile, not as a positive-volume category.",
        "Use the player's name naturally when it helps the sentence. Name usage is allowed in every category, including Defending and Errors & Discipline.",
        "Available category metrics:",
    ]
    if not category_values:
        lines.append("- None")
    else:
        for category, values in category_values.items():
            lines.append(f"- {category}: {', '.join(values)}")
    return "\n".join(lines)


def _build_phase_fit_context(player_card: Dict[str, Any], metric_docs: List[Dict[str, Any]]) -> str:
    position_counts = _normalized_position_counts(
        (player_card or {}).get("position_counts") or (player_card or {}).get("positionCounts")
    )
    is_goalkeeper = _is_goalkeeper_card(player_card or {})
    top_roles = _top_position_roles(player_card or {}, 2)
    phase_metrics = GK_PHASE_FIT_METRICS if is_goalkeeper else PHASE_FIT_METRICS
    required_phase_names = _required_phase_names(player_card or {})
    required_phases = ", ".join(required_phase_names)
    omitted_phases = [phase for phase in OUTFIELD_PHASES if phase not in required_phase_names]
    primary_role = top_roles[0] if top_roles else None
    role_family = _phase_role_family(player_card or {})
    taxonomy_roles = _phase_taxonomy_roles(player_card or {})
    taxonomy_role_text = ", ".join(f"{role}={round(weight)}%" for role, weight in taxonomy_roles) if taxonomy_roles else "None"
    role_distribution = "None"
    if position_counts:
        total = sum(position_counts.values())
        role_distribution = ", ".join(
            f"{role}={count} appearances / {round((count / total) * 100) if total else 0}%"
            for role, count in position_counts.items()
        )
    lines = [
        "\nPHASE_FIT_CONTEXT:",
        f"Required PHASE FIT bullets: {required_phases}.",
        f"Omitted PHASE FIT bullets: {', '.join(omitted_phases) if omitted_phases else 'None'}.",
        f"Phase role family: {role_family}.",
        f"Top two observed roles for phase logic: {', '.join(top_roles) if top_roles else 'None'}.",
        f"Primary observed role for phase logic: {primary_role or 'None'}.",
        f"Selected taxonomy roles after 20-point rule: {taxonomy_role_text}.",
        "Taxonomy role selection rule: if the first observed role is more than 20 percentage points ahead of the second role, use only the first role; otherwise use the first two roles and normalize their weights to 100.",
        "NEW PHASE FIT OUTPUT RULE: each phase must contain exactly two pipe-separated parts: (1) category percentage distribution, and (2) one ScoutWise perspective sentence.",
        "If PHASE_TAXONOMY_DISTRIBUTION contains multiple ROLE VIEW blocks for a phase, the distribution part must keep those role views separate using this exact format: 'ROLE: Category Name 42%, Category Name 58% || ROLE: Category Name 35%, Category Name 65%'.",
        "Category names in the distribution are strict machine labels: copy them exactly from PHASE_TAXONOMY_DISTRIBUTION. Do not translate, shorten, paraphrase, rename, or localize them even when the report language is Turkish; the UI translates these labels.",
        "The ROLE prefix is mandatory for every role view when multiple ROLE VIEW blocks exist. Never output only 'Category 42% || Category 58%' without the role labels.",
        "If PHASE_TAXONOMY_DISTRIBUTION contains one ROLE VIEW block for a phase, write only 'Category Name 42%, Category Name 58%' without a role prefix.",
        "Each role view's percentages must sum to 100 by itself. Do not merge role views into one combined distribution.",
        "The category percentages are metric-weighted using the available signals for each taxonomy category; do not equalize them unless the metric evidence is genuinely balanced.",
        "Write distribution entries as 'Category Name 42%' separated by commas. Do not use '=' signs.",
        "The perspective sentence must be one strong sentence using the distribution and available metric signals; do not add extra bullets or extra pipe parts.",
        f"CF in top two observed roles: {'yes' if 'CF' in top_roles else 'no'}.",
        f"CF is primary observed role: {'yes' if primary_role == 'CF' else 'no'}.",
        "If this player is a goalkeeper, write ONLY Build-up and Low Block; do not write Progression, Final Third, Mid Block, or High Block.",
        "For a goalkeeper, use only the GK taxonomy categories in PHASE_TAXONOMY_DISTRIBUTION.",
        "For a goalkeeper, Build-up means the scenario where the goalkeeper's team has the ball and uses the goalkeeper in first-phase possession, distribution, security, and pressure release.",
        "For a goalkeeper, Low Block means the scenario where the opponent has the ball and the goalkeeper protects the goal, box, aerial space, and last defensive line.",
        "Use taxonomy categories and available metric signals as reasoning evidence; mention only one or two metric values when they sharpen the sentence.",
        "Match-level interceptions, tackles, recoveries, and shooting metrics are indirect signals for pressing or off-ball runs. Do not claim those actions or their phase counts were directly observed.",
        f"Observed role distribution to consider in every phase: {role_distribution}.",
        "Phase interpretation must connect the selected taxonomy distribution with the player's statistical style and likely tactical behavior in that phase.",
        "If a phase has sparse metrics, infer cautiously from taxonomy role distribution, role constraints, team role, and available adjacent phase metrics. Do not mention missing data.",
        "The UI will show each phase with a vertical pitch and highlighted zone, so each explanation should focus on how the player fits that phase tactically.",
        "PHASE_TAXONOMY_DISTRIBUTION:",
    ]
    for phase in required_phase_names:
        distribution_sets = _phase_taxonomy_distribution_sets(player_card or {}, metric_docs, phase)
        if not distribution_sets:
            lines.append(f"- {phase}: No taxonomy distribution available; use role/context only.")
            continue
        lines.append(f"- {phase}:")
        for distribution_set in distribution_sets:
            role = distribution_set.get("role")
            lines.append(f"  - ROLE VIEW {role}:")
            for item in distribution_set.get("items") or []:
                signals = "; available signals: " + ", ".join(item["available_metrics"]) if item["available_metrics"] else ""
                metrics = "; category metrics: " + ", ".join(item["metrics"][:8]) if item.get("metrics") else ""
                lines.append(
                    f"    - {item['category']} {item['percentage']}% "
                    f"(from {item['source_role']}; {item['description']}{signals}{metrics})"
                )
    return "\n".join(lines)


def fetch_docs_for_favorite(
    db,
    player_identity: Dict[str, Any],
    limit_docs: int = 30,
) -> List[Dict[str, Any]]:
    club_player_id = player_identity.get("club_player_id") or player_identity.get("clubPlayerId")
    if club_player_id is not None:
        row = db.execute(
            text(
                """
                SELECT id, metadata, content
                FROM player_data
                WHERE id = :player_id
                LIMIT 1
                """
            ),
            {"player_id": club_player_id},
        ).mappings().first()
        if row:
            return [{"id": row["id"], "content": row.get("content"), "metadata": row.get("metadata")}]

    name = player_identity.get("name")
    if not name or not str(name).strip():
        return []

    name_raw = str(name).strip()
    name_norm = norm_name(name_raw)
    name_raw_q = player_name_pattern(name_raw)
    name_norm_q = player_name_pattern(name_norm)

    nat = player_identity.get("nationality")
    nat_raw = nat.strip() if isinstance(nat, str) else ""
    nat_q = f"%{nat_raw}%" if nat_raw else None

    rows = db.execute(
        text(
            """
            SELECT id, metadata, content
            FROM player_data
            WHERE
            (
                (metadata->>'player_name_norm') ILIKE :name_norm_q
                OR (metadata->>'player_name') ILIKE :name_raw_q
                OR (content ILIKE :name_raw_q)
            )
            AND (
                :nat_q IS NULL
                OR (metadata->>'nationality_name') ILIKE :nat_q
                OR (content ILIKE :nat_q)
            )
            ORDER BY id DESC
            LIMIT :lim
            """
        ),
        {
            "name_norm_q": name_norm_q,
            "name_raw_q": name_raw_q,
            "nat_q": nat_q,
            "lim": int(limit_docs),
        },
    ).mappings().all()

    if not rows:
        rows = db.execute(
            text(
                """
                SELECT id, metadata, content
                FROM player_data
                WHERE
                (
                    (metadata->>'player_name_norm') ILIKE :name_norm_q
                    OR (metadata->>'player_name') ILIKE :name_raw_q
                    OR (content ILIKE :name_raw_q)
                )
                ORDER BY id DESC
                LIMIT :lim
                """
            ),
            {"name_norm_q": name_norm_q, "name_raw_q": name_raw_q, "lim": int(limit_docs)},
        ).mappings().all()
    if not rows:
        return []

    best: Tuple[float, Optional[int]] = (-1.0, None)
    for row in rows:
        score = _score_candidate(row.get("metadata") or {}, player_identity)
        row_id = row.get("id")
        if row_id is not None and score > best[0]:
            best = (score, int(row_id))

    if best[1] is None:
        return [{"id": row["id"], "content": row.get("content"), "metadata": row.get("metadata")} for row in rows[:limit_docs]]

    doc = db.execute(
        text(
            """
            SELECT id, metadata, content
            FROM player_data
            WHERE id = :id
            LIMIT 1
            """
        ),
        {"id": best[1]},
    ).mappings().first()
    if not doc:
        return []

    return [{"id": doc["id"], "content": doc.get("content"), "metadata": doc.get("metadata")}]


def build_player_card_from_docs(metric_docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    card: Dict[str, Any] = {}

    for doc in metric_docs:
        meta = doc.get("metadata") or {}

        fields = {
            "name": _first_non_empty(meta.get("player_name"), meta.get("name"), meta.get("player")),
            "team": _first_non_empty(meta.get("team"), meta.get("team_name"), meta.get("club")),
            "league": _first_non_empty(meta.get("league"), meta.get("league_name")),
            "nationality": _first_non_empty(meta.get("nationality"), meta.get("nationality_name"), meta.get("country")),
            "gender": _first_non_empty(meta.get("gender")),
            "age": _first_non_empty(meta.get("age")),
            "height": _first_non_empty(meta.get("height"), meta.get("height_cm")),
            "weight": _first_non_empty(meta.get("weight"), meta.get("weight_kg")),
            "potential": _first_non_empty(meta.get("potential")),
            "form": _first_non_empty(meta.get("form")),
            "position_name": _first_non_empty(meta.get("position_name"), meta.get("position")),
        }
        for key, value in fields.items():
            if key not in card and value is not None:
                card[key] = value

        position_counts = _normalized_position_counts(meta.get("position_counts"))
        if position_counts and "position_counts" not in card:
            card["position_counts"] = position_counts

        position_names_seen = _normalized_position_names(meta.get("position_names_seen"))
        if position_names_seen and "position_names_seen" not in card:
            card["position_names_seen"] = position_names_seen

        if "position_count_total" not in card:
            total = _first_non_empty(meta.get("position_count_total"))
            if total is None and position_counts:
                total = sum(position_counts.values())
            if total is not None:
                card["position_count_total"] = total

        if "primary_position_code" not in card:
            primary = _role_short(_first_non_empty(meta.get("primary_position_code")))
            if not primary and position_counts:
                primary = next(iter(position_counts.keys()), None)
            if primary:
                card["primary_position_code"] = primary

        if "roles" not in card:
            if card.get("position_counts"):
                card["roles"] = list(card["position_counts"].keys())
            elif card.get("position_names_seen"):
                card["roles"] = card["position_names_seen"]
            elif card.get("position_name"):
                card["roles"] = [str(card["position_name"])]
            else:
                roles_raw = _first_non_empty(meta.get("roles"), meta.get("roles_json"), meta.get("position"), meta.get("position_name"))
                card["roles"] = _normalize_roles(roles_raw)

    if "roles" not in card:
        card["roles"] = [str(card["position_name"])] if card.get("position_name") else []

    return card


def _prepare_scouting_metric_docs(
    source_docs: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    source_docs = [doc for doc in source_docs if isinstance(doc, dict)]
    metric_docs = sanitize_scouting_documents(sanitize_percentages(source_docs))
    phase_docs = [
        {
            **clean,
            "metadata": {
                **clean["metadata"],
                "_phase_covered_support": _phase_support_coverage(source.get("metadata") or {}),
            },
        }
        for source, clean in zip(source_docs, metric_docs)
    ]
    return metric_docs, phase_docs


def _build_llm_input(
    player_card: Dict[str, Any],
    metric_docs: List[Dict[str, Any]],
    phase_metric_docs: List[Dict[str, Any]],
) -> str:
    parts: List[str] = ["PLAYER_CARD_JSON:", str(player_card or {}), "\nMETRIC_DOCUMENTS (newest first):"]
    parts.insert(0, _role_constraint_block(player_card))
    parts.insert(1, _build_metric_significance_block(metric_docs))
    parts.insert(2, _build_derived_efficiency_context(metric_docs))
    parts.insert(3, _build_category_metric_context(player_card, metric_docs))
    parts.insert(4, _build_phase_fit_context(player_card, phase_metric_docs))

    if not metric_docs:
        parts.append("[]")
    else:
        for doc in metric_docs[:30]:
            meta = doc.get("metadata") or {}
            content = (doc.get("content") or "").strip()
            if len(content) > 1200:
                content = content[:1200] + "..."
            parts.append(f"\n- doc_id: {doc.get('id')}")
            parts.append(f"  metadata: {meta}")
            parts.append(f"  content: {content}")

    return "\n".join(parts)


def generate_report_content(
    db,
    favorite_id: str,
    lang: str = "en",
    version: int = 1,
    player_identity: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    generation_started = time.perf_counter()
    identity = player_identity or {}
    docs = fetch_docs_for_favorite(db, player_identity=identity, limit_docs=30)
    player_card = build_player_card_from_docs(docs)

    for key, value in identity.items():
        if key not in player_card and value is not None:
            player_card[key] = value
    if identity.get("roles"):
        player_card["roles"] = identity["roles"]
    identity_counts = _normalized_position_counts(identity.get("position_counts") or identity.get("positionCounts"))
    if identity_counts:
        player_card["position_counts"] = identity_counts
        player_card["roles"] = list(identity_counts.keys())
        if not player_card.get("position_count_total"):
            player_card["position_count_total"] = sum(identity_counts.values())
        player_card["primary_position_code"] = next(iter(identity_counts.keys()), None)
    identity_names = _normalized_position_names(identity.get("position_names_seen") or identity.get("positionNamesSeen"))
    if identity_names and not player_card.get("position_names_seen"):
        player_card["position_names_seen"] = identity_names
    if identity.get("position_count_total") or identity.get("positionCountTotal"):
        player_card["position_count_total"] = identity.get("position_count_total") or identity.get("positionCountTotal")
    if identity.get("primary_position_code") or identity.get("primaryPositionCode"):
        player_card["primary_position_code"] = identity.get("primary_position_code") or identity.get("primaryPositionCode")
    for role_key in ("position_name", "position", "role"):
        if identity.get(role_key):
            player_card[role_key] = identity[role_key]
    for score_key in ("potential", "form"):
        if player_card.get(score_key) in (None, "") and identity.get(score_key) is not None:
            player_card[score_key] = identity[score_key]

    metric_docs, phase_metric_docs = _prepare_scouting_metric_docs(docs)
    content_json = {
        "favorite_player_id": favorite_id, "language": lang, "version": version,
        "player_identity": identity, "player_card": player_card,
        "metrics_docs": metric_docs, "report_text": "",
    }
    content_json = with_scouting_phase_evidence(content_json, phase_metric_docs=phase_metric_docs)
    source_metadata = (docs[0].get("metadata") or {}) if docs else {}
    content_json["domestic_percentiles"] = build_domestic_percentiles(db, source_metadata)
    emit_progress(content_json, "statistics")
    inputs = {"input_text": _build_llm_input(player_card, metric_docs, phase_metric_docs), "lang": lang}
    if is_streaming():
        report_text = ""
        last_sent = time.monotonic()
        for chunk in report_chain.stream(inputs):
            report_text += chunk
            if time.monotonic() - last_sent >= 1:
                emit_progress({"report_text": _normalize_report_narrative_titles(report_text, lang)})
                last_sent = time.monotonic()
    else:
        report_text = report_chain.invoke(inputs) or ""
    report_text = _normalize_report_narrative_titles(report_text.strip(), lang)
    content_json["report_text"] = report_text
    content_json["timing"] = {"generationMs": round((time.perf_counter() - generation_started) * 1000, 2),
                              "percentileMs": content_json["domestic_percentiles"]["computationMs"]}
    emit_progress(content_json, "narrative")
    return {"content": report_text, "content_json": content_json}
