"""
Semantic Compactor: Converts verbose natural language prompts (English, Spanish,
German, French, Portuguese, Italian, Chinese, Japanese, Russian) into ultra-dense
Token-Optimized Communication Protocol (TOCP) S-Expressions.
Supports 3-Tier Routing: Pass-through -> Multilingual Regex Compactor -> Universal Distiller.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import json
import re
from typing import Dict, List, Optional, Any, Tuple
from tokensafe.tokenizer import count_tokens
from tokensafe.distiller import UniversalDistiller
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.license_manager import LicenseManager
from tokensafe.paths import resolve_data_dir

class PromptCompactor:
    """Transforms verbose natural language requests into compact Intent IR across major world languages."""

    # Stop phrases per language. Only English (prompts mix it with code)
    # and the prompt's detected language are stripped: the full union removed
    # English words that are stop words elsewhere (German 'die', 'was', 'will';
    # Spanish/Italian 'con', 'a'; Portuguese 'do', 'e').
    STOP_PHRASES_BY_LANG: Dict[str, List[str]] = {
        "en": [
            # English courtesy, prepositions, fillers & directives
            r"\b(please|kindly|could you please|could you|would you mind|would you|thank you|thanks in advance|thanks)\b",
            r"\b(hello|hi there|hi|hey|good morning|good evening|good afternoon)\b",
            r"\b(listen|look|basically|anyway|actually|to be honest|just)\b",
            r"\b(can you help me with|can you help me|can you|help me to|help me|i want you to|i would like you to|i need to|i want to|we need to|lets|let's)\b",
            r"\b(make sure to|make sure that|tell me how to|show me how to|what is the reason|how can i)\b",
            r"\b(in file|inside file|the function|the method|the class|file|function|method|class|project|code)\b",
            r"\b(add to it|make it|so that it)\b",
            r"\b(and|with|on|at|for|from|to|the|a|an|in|of|is|are|it|its|this|that|these|those)\b",
        ],
        "es": [
            # Spanish (Español)
            r"\b(por\s+favor|muchas\s+gracias|gracias|te\s+agradecer[ií]a|agradezco)\b",
            r"\b(hola|buenos\s+d[ií]as|buenas\s+tardes|buenas\s+noches|saludos)\b",
            r"\b(mira|oye|b[aá]sicamente|en\s+realidad|de\s+hecho|a\s+ver)\b",
            r"\b(puedes\s+ayudarme|puedes|podr[ií]as|ay[uú]dame|necesito\s+que|quiero\s+que|vamos\s+a)\b",
            r"\b(aseg[uú]rate\s+de|dime\s+c[oó]mo|mu[eé]strame|cu[aá]l\s+es\s+el\s+problema|c[oó]mo\s+puedo)\b",
            r"\b(en\s+el\s+archivo|del\s+archivo|el\s+archivo|archivo|la\s+funci[oó]n|funci[oó]n|el\s+m[eé]todo|m[eé]todo|la\s+clase|clase|el\s+c[oó]digo|c[oó]digo|proyecto)\b",
            r"\b(para\s+que|de\s+modo\s+que|y|con|en|de|a|el|la|los|las|un|una|unos|unas|este|esta|esto|es|son|por)\b",
        ],
        "de": [
            # German (Deutsch)
            r"\b(bitte|vielen\s+dank|danke\s+im\s+voraus|danke\s+schön|danke)\b",
            r"\b(hallo|guten\s+tag|guten\s+morgen|guten\s+abend|grüß\s+gott)\b",
            r"\b(schau\s+mal|eigentlich|im\s+grunde|übrigens|quasi)\b",
            r"\b(kannst\s+du\s+mir\s+helfen|kannst\s+du|könntest\s+du|hilf\s+mir|ich\s+brauche|ich\s+möchte|wir\s+müssen|lass\s+uns)\b",
            r"\b(stelle\s+sicher|sag\s+mir|zeige\s+mir|was\s+ist\s+der\s+grund|wie\s+kann\s+ich)\b",
            r"\b(in\s+der\s+datei|aus\s+der\s+datei|die\s+datei|datei|die\s+funktion|funktion|die\s+methode|methode|die\s+klasse|klasse|der\s+code|code|projekt)\b",
            r"\b(damit|sodass|und|mit|auf|für|von|zu|der|die|das|den|dem|ein|eine|dies|diese|ist|sind)\b",
        ],
        "fr": [
            # French (Français)
            r"\b(s'il\s+vous\s+pla[iî]t|s'il\s+te\s+pla[iî]t|svp|stp|merci\s+d'avance|merci\s+beaucoup|merci)\b",
            r"\b(bonjour|bonsoir|salut|coucou|bienvenue)\b",
            r"\b([eé]coute|regarde|en\s+fait|fondamentalement|au\s+fait|bref)\b",
            r"\b(peux-tu\s+m'aider|peux-tu|pourrais-tu|aide-moi|j'ai\s+besoin\s+de|je\s+veux\s+que|il\s+faut\s+que)\b",
            r"\b(assure-toi\s+de|dis-moi\s+comment|montre-moi|quelle\s+est\s+la\s+raison|comment\s+faire)\b",
            r"\b(dans\s+le\s+fichier|du\s+fichier|le\s+fichier|fichier|la\s+fonction|fonction|la\s+m[eé]thode|m[eé]thode|la\s+classe|classe|le\s+code|code|projet)\b",
            r"\b(pour\s+que|afin\s+que|et|avec|sur|dans|pour|de|le|la|les|un|une|des|ce|cette|ces|est|sont)\b",
        ],
        "pt": [
            # Portuguese (Português)
            r"\b(por\s+favor|muito\s+obrigado|obrigado|obrigada|valeu|grato)\b",
            r"\b(ol[aá]|bom\s+dia|boa\s+tarde|boa\s+noite|fala|e\s+a[ií])\b",
            r"\b(olha|veja|basicamente|na\s+verdade|ent[aã]o)\b",
            r"\b(voc[eê]\s+pode|poderia|ajude-me|me\s+ajuda|preciso\s+que|quero\s+que|vamos)\b",
            r"\b(certifique-se\s+de|me\s+diga\s+como|me\s+mostre|qual\s+[eé]\s+o\s+motivo|como\s+posso)\b",
            r"\b(no\s+arquivo|do\s+arquivo|o\s+arquivo|arquivo|a\s+funç[aã]o|funç[aã]o|o\s+m[eé]todo|m[eé]todo|a\s+classe|classe|o\s+c[oó]digo|c[oó]digo|projeto)\b",
            r"\b(para\s+que|de\s+modo\s+que|e|com|em|de|a|o|a|os|as|um|uma|este|esta|isso|isto|[eé]|s[aã]o)\b",
        ],
        "it": [
            # Italian (Italiano)
            r"\b(per\s+favore|per\s+cortesia|grazie\s+mille|grazie)\b",
            r"\b(ciao|buongiorno|buonasera|salve)\b",
            r"\b(puoi|potresti|aiutami|ho\s+bisogno\s+di|voglio\s+che)\b",
            r"\b(nel\s+file|dal\s+file|il\s+file|file|la\s+funzione|funzione|il\s+metodo|metodo|la\s+classe|classe|il\s+codice|codice|progetto)\b",
            r"\b(in\s+modo\s+che|affinch[eé]|e|con|su|in|di|a|il|lo|la|i|gli|le|un|uno|una|questo|questa|[eè]|sono)\b",
        ],
        "ru": [
            # Russian (Русский)
            r"\b(пожалуйста|будь добр|будь любезен|если не трудно|заранее спасибо|спасибо|благодарю)\b",
            r"\b(привет|здравствуй|здравствуйте|добрый день|добрый вечер|доброе утро|хай|салют)\b",
            r"\b(слушай|смотри|короче|кстати|в общем|в общем-то|дело в том что)\b",
            r"\b(можешь ли ты|можешь|не мог бы ты|помоги мне|помоги пожалуйста|мне нужно|я хочу чтобы ты|я хочу|нужно чтобы|надо чтобы|надо|нужно|давай)\b",
            r"\b(подскажи как|подскажи пожалуйста|подскажи|расскажи как|сделай так чтобы|сделай пожалуйста|попробуй|попробуем)\b",
            r"\b(как думаешь|как считаешь|по твоему мнению|в чем проблема|почему|почему падает|не работает)\b",
            r"\b(в файле|из файла|внутри файла|файле|файл|функцию|функция|функции|метод|методе|метода|класс|классе|класса|код|кода|строку|строка|проект|проекта|проекте|описани\w*|пояснени\w*|информаци\w*)\b",
            r"\b(добавь туда|сделай её|сделай его|сделай их|чтобы было|чтобы он|чтобы она|чтобы оно|для этого|для того чтобы)\b",
            # Note: «не» (negation) is deliberately NOT stripped — removing it inverted
            # the meaning of prompts like "не удаляй файл" ("do not delete the file").
            r"\b(и|в|на|с|при|по|к|из|у|о|об|от|под|над|для|бы|ли|же|то|это|этот|эта|эти|он|она|оно|они|ему|ей|им|их|его|ее)\b",
        ],
        "zh": [
            # Chinese (中文)
            r"(请|麻烦|谢谢|多谢|你好|您好|早上好|晚上好)",
            r"(你看|其实|基本上|你能|可以帮我|帮我|我需要|我想|我们要|让我们)",
            r"(请问|为什么|怎么做|如何|看一下)",
            r"(在文件|文件里|文件|中的|函数|方法|类|代码|项目)",
            r"(为了|以便|并且|和|与|在|从|把|将|使|让|的|了|是|这|那)",
        ],
        "ja": [
            # Japanese (日本語)
            r"(お願いします|お願い|ありがとう|よろしく|こんにちは|おはよう|こんばんは)",
            r"(できますか|手伝って|必要があります|したい|しましょう|教えて|どうやって|なぜ)",
            r"(ファイル内|ファイル|関数|メソッド|クラス|コード|プロジェクト)",
            r"(のために|ように|そして|で|に|を|は|が|の|と|から|へ|これ|それ)",
        ],
        "uk": [
            # Ukrainian (Українська) — never strip «не» / «ні» negations
            r"\b(будь\s+ласка|дякую|щиро\s+дякую|заздалегідь\s+дякую)\b",
            r"\b(привіт|вітаю|добрий\s+день|добрий\s+вечір|доброго\s+ранку)\b",
            r"\b(слухай|дивись|коротше|до\s+речі|загалом|мені\s+потрібно|треба\s+щоб|хочу\s+щоб|потрібно|треба|давай|можеш|допоможи)\b",
            r"\b(у\s+файлі|в\s+файлі|з\s+файлу|файлі|файл|функцію|функція|функції|метод|методі|клас|класі|код|коду|проєкт|проєкту|проект)\b",
            r"\b(і|та|в|у|на|з|із|до|для|від|під|над|про|що|це|цей|ця|ці|його|її|їх)\b",
        ],
        "ar": [
            # Arabic (العربية) — never strip «لا» / «لن» / «لم» / «بدون» negations
            r"(من\s+فضلك|لو\s+سمحت|شكراً|شكرا|جزاك\s+الله)",
            r"(مرحباً|مرحبا|أهلاً|اهلا|السلام\s+عليكم|صباح\s+الخير|مساء\s+الخير)",
            r"(هل\s+يمكنك|يمكنك|ساعدني|أريد\s+منك|أريد\s+أن|أحتاج\s+إلى|نحتاج\s+إلى|من\s+أجل|بالنسبة\s+لـ)",
            r"(في\s+الملف|داخل\s+الملف|الملف|ملف|الدالة|دالة|الوظيفة|الكلاس|الفئة|الكود|المشروع)",
            r"(?<![^\s])(?:و|في|على|من|إلى|عن|مع|هذا|هذه|ذلك|تلك|التي|الذي|هو|هي)(?=\s|$)",
        ],
        "ko": [
            # Korean (한국어) — never strip «안» / «말고» / «마세요» / «하지 마» negations
            r"(부탁드립니다|부탁합니다|부탁해요|부탁해|감사합니다|고맙습니다|고마워|안녕하세요|안녕)",
            r"(해\s*줄\s*수\s*있나요|할\s*수\s*있나요|도와주세요|도와줘|필요합니다|원합니다|싶습니다|알려주세요|어떻게|왜)",
            r"(파일에서|파일의|파일|함수|메서드|클래스|코드|프로젝트)",
            r"(그리고|위해서|위해|대해서|대해|이것|그것|저것)",
        ],
        "tr": [
            # Turkish (Türkçe) — never strip negated verb suffixes (-me/-ma)
            r"\b(lütfen|teşekkür\s+ederim|teşekkürler|sağ\s+ol|merhaba|selam|günaydın|iyi\s+akşamlar)\b",
            r"\b(yardım\s+eder\s+misin|yardım\s+et|yapabilir\s+misin|istiyorum|lazım|gerekiyor|bana|söyle|nasıl|neden)\b",
            r"\b(dosyasında|dosyasını|dosya|fonksiyonunu|fonksiyon|metodu|metot|sınıfı|sınıf|kodu|kod|proje)\b",
            r"\b(ve|ile|için|gibi|bu|şu|o|bir|de|da|olan)\b",
        ],
        "pl": [
            # Polish (Polski) — never strip «nie» / «nigdy» / «bez» negations
            r"\b(proszę|dziękuję|z\s+góry\s+dziękuję|cześć|hej|dzień\s+dobry|dobry\s+wieczór)\b",
            r"\b(czy\s+możesz|możesz|pomóż\s+mi|potrzebuję|chcę\s+żebyś|chcę|musimy|powiedz\s+mi|jak|dlaczego)\b",
            r"\b(w\s+pliku|z\s+pliku|pliku|plik|funkcję|funkcja|metodę|metoda|klasę|klasa|kodu|kod|projekt)\b",
            r"\b(i|oraz|w|na|z|do|dla|od|żeby|aby|to|ten|ta|te|jest|są)\b",
        ],
    }
    STOP_PHRASES = [p for _lang in STOP_PHRASES_BY_LANG.values() for p in _lang]

    # Distinctive function words per Latin-script language, used only to pick
    # which stop-phrase set applies (see _stop_phrases_for).
    _LANG_MARKERS = {
        "en": re.compile(r"\b(the|and|is|are|to|of|for|with|this|that|it|please|should|does)\b", re.I),
        "es": re.compile(r"\b(el|los|las|que|por|para|con|una|del|est[aá]|qu[eé]|c[oó]mo|puedes|archivo)\b", re.I),
        "de": re.compile(r"\b(der|die|das|und|ist|nicht|mit|ich|bitte|eine|datei|kannst|warum)\b", re.I),
        "fr": re.compile(r"\b(le|les|des|est|pour|avec|une|je|dans|pas|fichier|peux|pourquoi)\b", re.I),
        "pt": re.compile(r"\b(os|n[aã]o|com|uma|para|voc[eê]|est[aá]|do|da|arquivo|pode)\b", re.I),
        "it": re.compile(r"\b(il|lo|gli|che|non|per|una|sono|della|puoi|perch[eé]|codice)\b", re.I),
        "tr": re.compile(r"\b(lütfen|için|ile|dosya\w*|fonksiyon\w*|silme\w*|günaydın|teşekkür\w*|neden|nasıl|bu|bir)\b", re.I),
        "pl": re.compile(r"\b(proszę|dziękuję|nie|żeby|plik\w*|funkcj\w*|usuwaj|dlaczego|możesz|oraz|jest|są)\b", re.I),
    }
    _CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
    _UK_SPECIFIC_RE = re.compile(r"[іїєґІЇЄҐ]")
    _UK_MARKERS_RE = re.compile(r"\b(будь\s+ласка|дякую|потрібно|треба|зроби|виправ|перевір|поясни|видаляй)\b", re.I)
    _ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
    _HANGUL_RE = re.compile(r"[\uAC00-\uD7AF\u1100-\u11FF]")
    _KANA_RE = re.compile(r"[\u3040-\u30FF]")
    _HAN_RE = re.compile(r"[\u4E00-\u9FFF]")

    @classmethod
    def detect_language(cls, text: str) -> str:
        """Best-guess prompt language: en, es, de, fr, pt, it, ru, uk, zh, ja, ko, ar, tr or pl."""
        text = text or ""
        if cls._KANA_RE.search(text):
            return "ja"
        if cls._HANGUL_RE.search(text):
            return "ko"
        if cls._HAN_RE.search(text):
            return "zh"
        if len(cls._ARABIC_RE.findall(text)) >= 2:
            return "ar"
        if len(cls._CYRILLIC_RE.findall(text)) >= 3:
            if cls._UK_SPECIFIC_RE.search(text) or cls._UK_MARKERS_RE.search(text):
                return "uk"
            return "ru"
        scores = {lang: len({m.lower() for m in rx.findall(text)}) for lang, rx in cls._LANG_MARKERS.items()}
        best = max((l for l in scores if l != "en"), key=lambda l: scores[l])
        if scores[best] >= 2 and scores[best] > scores["en"]:
            return best
        return "en"

    @classmethod
    def _stop_phrases_for(cls, text: str) -> List[str]:
        lang = cls.detect_language(text)
        phrases = list(cls.STOP_PHRASES_BY_LANG["en"])
        if lang != "en":
            phrases.extend(cls.STOP_PHRASES_BY_LANG.get(lang, []))
        return phrases

    ACTION_PATTERNS = [
        ("TEST", re.compile(
            r"\b(test|spec|assert|coverage|unit[\s_-]?test|e2e|"
            r"probar|prueba\w*|testear\w*|"
            r"testen\w*|"
            r"tester\w*|"
            r"testar\w*|teste\w*|"
            r"collaudar\w*|"
            r"тест\w*|протестируй\w*|покрыт\w*\s+тест\w*|протестуй\w*|тестуван\w*|"
            r"testuj\w*|przetestuj\w*|testów|testy)\b|"
            r"(测试|单测|断言|テスト|単体テスト|테스트|단위\s*테스트|اختبار|اختبر)",
            re.I
        )),
        ("DEPLOY", re.compile(
            r"\b(deploy|release|publish|ship|"
            r"despleg\w*|publi(?:car|ca|can|que|quen|cad[oa]s?|caci[oó]n|cou|camos|cando)|lanz\w*|"
            r"bereitstell\w*|veröffentlich\w*|releas\w*|"
            r"déploy\w*|"
            r"implant(?:ar|a|e|em|ação|ado|ada|ou)|"
            r"rilasci\w*|"
            r"выкат\w*|задепло\w*|опублику\w*|релиз\w*)\b|"
            r"(部署|发布|上线|デプロイ|リリース|公開)",
            re.I
        )),
        ("BENCHMARK", re.compile(
            r"\b(benchmark|bench|profil(?:ing|er|ieren|iere|iert|ar|ando|ado)|"
            r"evaluar|medir\s+rendimiento|"
            r"profiling|leistungsmessung|"
            r"analyser\s+la\s+performance|"
            r"замер\w*|бенчмарк\w*|профайлинг\w*)\b|"
            r"(基准测试|压测|性能分析|ベンチマーク|性能測定)",
            re.I
        )),
        ("DOCS", re.compile(
            r"\b(document\w*|readme|docs?|docstring|swagger|"
            r"documentar|documento\w*|documentaci[oó]n|"
            r"dokumentier\w*|dokumentation|"
            r"documentaç[aã]o|"
            r"documentare|"
            r"документ\w*|доку\b|дока\b|документаци\w*|комментар\w*)\b|"
            r"(文档|说明文档|注释|ドキュメント|文書化|コメント)",
            re.I
        )),
        ("CLEAN", re.compile(
            r"\b(clean(?:up)?|remove|delete|prune|vacuum|"
            r"limpi\w*|elimin\w*|borr(?:ar|a|e|en|ad[oa]s?|ando)|quit(?:ar|a|en|ad[oa]s?|ando)|"
            r"bereinig\w*|lösch\w*|entfern\w*|aufräum\w*|"
            r"nettoy\w*|supprim\w*|effac\w*|"
            r"remov\w*|exclu(?:ir|a|i|am|ído|ída|indo)|apag\w*|"
            r"pulir\w*|"
            r"удал\w*|почист\w*|очист\w*|сотри|видал\w*|прибер\w*|"
            r"sil(?:\s|$)|kaldır\w*|temizle\w*|"
            r"usuń|usuwaj|wyczyść|skasuj)\b|"
            r"(清理|清除|删除|クリーンアップ|削除|クリーン|삭제|제거|정리|지우|حذف|مسح|إزالة|ازالة|تنظيف|تحذف|تمسح|تزيل)",
            re.I
        )),
        ("CONFIG", re.compile(
            r"\b(config(?:ure)?|setup|env|"
            r"configur\w*|ajust\w*|"
            r"einricht\w*|"
            r"настро\w*|конфигур\w*|сконфигурируй)\b|"
            r"(配置|设置|环境|設定|構成|セットアップ)",
            re.I
        )),
        ("UPDATE", re.compile(
            r"\b(update|upgrade|bump|"
            r"actualiz\w*|"
            r"updat\w*|"
            r"mettre\s+à\s+jour|"
            r"atualiz\w*|"
            r"aggiorn\w*|"
            r"обнов\w*|актуализируй\w*|подними\s+верси\w*)\b|"
            r"(更新|升级|アップグレード)",
            re.I
        )),
        ("OPTIMIZE", re.compile(
            r"\b(optimize|speed\s*up|perf|memory\s*leak|latency|"
            r"optimiz\w*|aceler\w*|"
            r"beschleunig\w*|"
            r"accélér\w*|"
            r"otimiz\w*|"
            r"ottimizz\w*|"
            r"ускор\w*|оптимизируй\w*|быстрее)\b|"
            r"(优化|加速|性能提升|最適化|高速化)",
            re.I
        )),
        ("REFACTOR", re.compile(
            r"\b(refactor|rewrite|restructure|"
            r"refactoriz\w*|reescrib\w*|reestructur\w*|"
            r"refaktorisier\w*|umschreib\w*|umstrukturier\w*|"
            r"refactoris\w*|réécr\w*|restructur\w*|"
            r"refator\w*|reescrev\w*|"
            r"rifattorizz\w*|"
            r"перепиш\w*|перепис\w*|отрефактор\w*|передел\w*|модернизируй\w*)\b|"
            r"(重构|重写|改构|リファクタリング|再構築|書き直し)",
            re.I
        )),
        ("DEBUG", re.compile(
            r"\b(fix|fixes|debug|resolve|errors?|bugs?|issues?|broken|fail(?:s|ed|ing|ure)?|crash(?:es|ed|ing)?|build\s*fail\w*|"
            r"arregl\w*|correg\w*|repar(?:ar|a|e|en|ad[oa]s?|ando)|depur\w*|fall(?:a|an|ar|e|en|o|ó|ando|ad[oa]s?|ido)|"
            r"beheb\w*|reparier\w*|fehlschlag\w*|fehler\w*|korrigier\w*|"
            r"corrig\w*|répar\w*|débogu\w*|bogue\w*|"
            r"consert\w*|falha\w*|"
            r"risolv\w*|guast\w*|"
            r"почин\w*|исправ\w*|баг\w*|ошибк\w*|не\s*работает|пада\w*|падени\w*|не\s*собирается|собирается|не\s*компилируется|сборк\w*|билд\w*|виправ\w*|помилк\w*|"
            r"napraw\w*|błąd|błędy|błęd\w*|düzelt\w*|hata\w*)\b|"
            r"(修复|修好|调试|报错|错误|崩溃|修正|デバッグ|バグ|エラー|不具合|수정|오류|버그|고쳐|أصلح|إصلاح|خطأ)",
            re.I
        )),
        ("CREATE", re.compile(
            r"\b(create|add|implement|build|write|new|generate|"
            r"cre(?:ar|a|e|en|ad[oa]s?|amos|ando)|añad\w*|agreg\w*|implement\w*|escrib\w*|gener(?:ar|a|e|en|ad[oa]s?|ando)|"
            r"erstell\w*|hinzufüg\w*|bau(?:e|en|t)|"
            r"cré\w*|ajout\w*|écr\w*|"
            r"adicion\w*|escrev\w*|"
            r"creare|aggiung\w*|"
            # Imperative/infinitive forms only: the participles 'создано',
            # 'добавлен', 'сделано' describe existing state ("всё ли правильно
            # сделано?") and made audit questions compile to CREATE.
            r"созда(?!н)\w*|добав(?!лен)\w*|напиш\w*|реализу\w*|сдела(?:й|йте|ть|ем|ешь))\b|"
            r"(创建|添加|实现|编写|新建|生成|作成|追加|実装|書く|新規)",
            re.I
        )),
        ("AUDIT", re.compile(
            r"\b(audit|review|check|security|analyze|verify|assess\w*|evaluat\w*|"
            r"auditar|revisar|verificar|analizar|"
            r"überprüf\w*|prüf\w*|analysier\w*|auditier\w*|"
            r"auditer|inspect\w*|vérifi\w*|"
            r"ispezion\w*|"
            r"провер\w*|проанализируй\w*|аудит\w*|ревью|оцени\w*|перевір\w*|аналізуй\w*|kontrol\w*|sprawdź\w*)\b|"
            r"(审查|审核|检查|分析|验证|監査|レビュー|確認|診断|解析|検証|검사|검토|분석|확인|فحص|مراجعة|تحليل)",
            re.I
        )),
        ("RUN", re.compile(
            r"\b(run|execute|start|launch|"
            r"ejecutar|iniciar|lanzar|"
            r"ausführen|starten|"
            r"exécuter|démarrer|"
            r"rodar|"
            r"eseguire|"
            r"запуст\w*|выполн\w*|старту\w*)\b|"
            r"(运行|执行|启动|実行|起動|開始)",
            re.I
        )),
        ("EXPLAIN", re.compile(
            r"\b(explain|why|how\s+does|what\s+is|clarify|"
            r"explicar|por\s+qu[eé]|c[oó]mo\s+funciona|qu[eé]\s+es|"
            r"erklären|warum|wie\s+funktioniert|was\s+ist|"
            r"expliquer|pourquoi|comment\s+fonctionne|"
            r"spiegare|perch[eé]|come\s+funziona|"
            r"объясн\w*|почему|как\s+работает|что\s+делает|поясн\w*|чому|як\s+працює|"
            r"wyjaśnij\w*|dlaczego|jak\s+działa|açıkla\w*|neden|nasıl\s+çalış\w*)\b|"
            r"(解释|为什么|如何工作|什么作用|说明|説明|なぜ|どう動く|どういうこと|解説|설명|어떻게\s*동작|왜|اشرح|لماذا|كيف\s+يعمل)",
            re.I
        )),
    ]

    # Extension alternation is sorted LONGEST-FIRST at class-definition time:
    # a naive "ts|js|tsx|jsx" order (plus no trailing word boundary) made the
    # regex match 'file.ts' inside 'file.tsx' and truncate the extracted
    # target_file (QA sweep finding on real repos: App.tsx -> App.ts).
    # Longest-first + \b is prefix-safe for every current and future extension.
    _FILE_EXTS = sorted(
        (
            "tsx", "jsx", "cpp", "hpp", "ts", "js", "py", "go", "rs", "java",
            "c", "h", "json", "yaml", "yml", "md", "mdx", "proto", "toml",
            "sql", "html", "css", "scss", "sh", "bash", "zsh", "lock", "vue",
            "svelte", "graphql", "prisma", "rb", "php", "swift", "kt", "scala",
            "dart", "mjs", "cjs", "lua", "cs", "fs", "vb", "ex", "exs", "erl",
            "clj", "zig", "nim",
        ),
        key=len,
        reverse=True,
    )
    FILE_REGEX = re.compile(
        r'(?:'
        r'(?:[\w\-\./\\@+（）()][\w\-\./\\@+（）() ]*[\/\\])?[\w\-\.+（）()@]+\.(?:' + "|".join(_FILE_EXTS) + r')\b'
        r'|(?:\.env(?:\.[\w\-]+)?|\.gitignore|\.dockerignore|\.prettierrc[\w\.\-]*|\.eslintrc[\w\.\-]*|\.npmignore|\.npmrc|\.yarnrc)'
        r'|\b(?:Dockerfile(?:\.[\w\-]+)?|Makefile|Procfile|Gemfile|Vagrantfile|Containerfile)\b'
        r'|\b(?:README(?:\.md)?|LICENSE|CHANGELOG(?:\.md)?)\b'
        r')',
        re.I
    )

    # Space-tolerant path extraction: Swift-style dirs ('Splay Tree/SplayTree.swift')
    # contain spaces, so the leading directory group may include them; that can
    # drag in sentence fillers ('look at docs/a.py') — trimmed below.
    _PATH_NOISE_WORDS = frozenset((
        "please", "look", "at", "in", "the", "a", "an", "file", "open", "read",
        "see", "check", "review", "edit", "fix", "update", "modify", "show",
        "find", "inspect", "refactor", "and", "to", "of", "on", "for",
        "изучи", "открой", "прочитай", "файл", "в", "на",
        "у", "файлі", "в", "ملف", "الملف", "في", "pliku", "plik", "dosyasında", "dosya",
    ))

    @classmethod
    def _trim_path_noise(cls, path: str) -> str:
        """Space-tolerant FILE_REGEX can drag sentence words into the match
        ('function calculate_tax in src/billing.py', 'please look at Splay
        Tree/SplayTree.swift'). Everything BEFORE the LAST noise word is
        sentence context — keep only the tail after it."""
        tokens = path.split(" ")
        last_noise = -1
        for i, tok in enumerate(tokens[:-1]):  # the final token is path material
            if tok.strip().lower() in cls._PATH_NOISE_WORDS:
                last_noise = i
        return " ".join(tokens[last_noise + 1:]) if last_noise >= 0 else path

    TRAIT_MAPPINGS = [
        (re.compile(r"\b(async|асинхронн\w*|as[ií]ncron\w*|asynchrone|asynchron)\b|(异步|非同期)", re.I), "async"),
        (re.compile(r"\b(sync|синхронн\w*|s[ií]ncron\w*|synchrone|synchron)\b|(同步)", re.I), "sync"),
        (re.compile(r"\b(redis|редис)\b", re.I), "redis"),
        (re.compile(r"\b(cache|кэш\w*|кеш\w*|cach[eé]|speicher)\b|(缓存|キャッシュ)", re.I), "cache"),
        (re.compile(r"\b(lru)\b", re.I), "lru"),
        (re.compile(r"\b(postgres|postgresql|постгрес)\b", re.I), "postgres"),
        (re.compile(r"\b(sqlite)\b", re.I), "sqlite"),
        (re.compile(r"\b(mysql)\b", re.I), "mysql"),
        (re.compile(r"\b(prisma|призма)\b", re.I), "prisma"),
        (re.compile(r"\b(docker|докер)\b", re.I), "docker"),
        (re.compile(r"\b(jwt|auth|авторизац\w*|autenticaci[oó]n|authentification)\b|(认证|認証)", re.I), "jwt"),
        (re.compile(r"\b(oauth)\b", re.I), "oauth"),
        (re.compile(r"\b(zero_alloc|без\s+аллокаций|sin\s+asignaciones|ohne\s+allokation)\b", re.I), "zero_alloc"),
        (re.compile(r"\b(typesafe|типизац\w*|типобезопасн\w*|типами|типы|tipado|typesécurisé|typsicher)\b|(类型安全|型安全)", re.I), "typesafe"),
        (re.compile(r"\b(tailwind)\b", re.I), "tailwind"),
        (re.compile(r"\b(unit[\s_-]?test|юнит\w*|prueba\s+unitaria|test\s+unitaire)\b|(单测|単体テスト)", re.I), "unit_test"),
        (re.compile(r"\b(e2e)\b", re.I), "e2e"),
        (re.compile(r"\b(mock|мок\w*)\b", re.I), "mock"),
        (re.compile(r"\b(npm)\b", re.I), "npm"),
        (re.compile(r"\b(pypi)\b", re.I), "pypi"),
        (re.compile(r"\b(gemini|гемини)\b", re.I), "gemini"),
        (re.compile(r"\b(deepseek|дипсик)\b", re.I), "deepseek"),
        (re.compile(r"\b(swagger|openapi)\b", re.I), "swagger"),
        (re.compile(r"\b(rest|api)\b", re.I), "rest"),
        (re.compile(r"\b(graphql)\b", re.I), "graphql"),
        (re.compile(r"\b(grpc)\b", re.I), "grpc"),
        (re.compile(r"\b(websocket|ws)\b", re.I), "websocket"),
        (re.compile(r"\b(sse)\b", re.I), "sse"),
        (re.compile(r"\b(react)\b", re.I), "react"),
        (re.compile(r"\b(vite)\b", re.I), "vite"),
        (re.compile(r"\b(nextjs|next\.js)\b", re.I), "nextjs"),
        (re.compile(r"\b(git|github)\b", re.I), "git"),
        (re.compile(r"\b(ci|github_actions|action)\b", re.I), "ci"),
        (re.compile(r"\b(mcp)\b", re.I), "mcp"),
        (re.compile(r"\b(crypto|ed25519|aes|cripto|krypto|cryptographie)\b|(加密|暗号化)", re.I), "crypto"),
    ]

    SYMBOL_KEYWORDS = (
        r"(?:function|función|funcion|funktion|fonction|função|funcao|funzione|функци[яиейюь]*|функці[яіїйюь]*|funkcj[aęiy]\w*|fonksiyon\w*|الدالة|دالة|للدالة|"
        r"method|método|metodo|methode|méthode|метод[аеуомы]*|metod[aęy]\w*|metot\w*|"
        r"class|clase|klasse|classe|класс[аеуомы]*|клас[ауі]*|klas[aęy]\w*|sınıf\w*|"
        r"handler|gestionnaire|gestore|хэндлер\w*|"
        r"endpoint|эндпоинт\w*|enrutador|"
        r"component|componente|composant|komponente|компонент\w*|"
        r"route|ruta|роут\w*|"
        r"hook|хук\w*|"
        r"service|servicio|serviço|servizio|dienst|сервис\w*|сервіс\w*|"
        r"controller|controlador|contrôleur|controleur|контроллер\w*|контролер\w*|"
        r"variable|variável|variavel|variabile|переменн[уюаяые]+|змінн\w*|"
        r"interface|interfaz|schnittstelle|interfaccia|интерфейс\w*|інтерфейс\w*|"
        r"type|tipo|typ|тип\w*|"
        r"struct|estructura|struktur|structure|struttura|структур\w*|"
        r"symbol|símbolo|simbolo|symbole|символ\w*)"
    )
    SYMBOL_REGEX_KEYWORD = re.compile(SYMBOL_KEYWORDS + r"\s+[`'\"\(]?([a-zA-Z_][a-zA-Z0-9_]*)", re.I)
    SYMBOL_CJK_KW = r"(?:函数|方法|类|接口|类型|结构体|变量|端点|组件|関数|メソッド|クラス|ハンドラー|エンドポイント|コンポーネント|変数|型|構造体|함수|메서드|클래스|인터페이스|타입|구조체|변수|엔드포인트|컴포넌트)"
    SYMBOL_REGEX_CJK_PREFIX = re.compile(SYMBOL_CJK_KW + r"[\s`'\"\(]*([a-zA-Z_][a-zA-Z0-9_]*)")
    SYMBOL_REGEX_CJK_SUFFIX = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)[\s`'\"\)]*" + SYMBOL_CJK_KW)
    SYMBOL_REGEX_BACKTICK = re.compile(r"`([a-zA-Z_][a-zA-Z0-9_]*)`")
    SYMBOL_REGEX_CALL = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\(\)")

    # Question / review shape. A mutating verb that occurs only inside question
    # sentences ("How do I add X?", "Всё ли правильно сделано?") does not ask
    # for that mutation, so it must not compile to CREATE/REFACTOR/...
    _QUESTION_LEAD = re.compile(
        r"^\s*(?:\d+[.)]\s*)?(?:"
        r"how|what|why|which|where|when|who|is|are|does|did|was|were|has|"
        r"как\w*|что|почему|зачем|где|когда|какой|какая|какие|каков\w*|"
        r"як|що|чому|навіщо|де|коли|який|яка|які|"
        r"jak|co|dlaczego|gdzie|kiedy|"
        r"nasıl|ne|neden|nerede|ne\s+zaman|"
        r"كيف|ما|ماذا|لماذا|أين|متى)\b",
        re.I,
    )
    # Russian interrogative particle: "засинкано ли", "всё ли", "есть ли".
    _RU_LI_PARTICLE = re.compile(r"\w\s+(?:ли|чи)\b", re.I)
    _REVIEW_LEAD = re.compile(
        r"^\s*(?:\d+[.)]\s*)?(?:check|verify|review|assess|evaluate|audit|"
        r"провер\w*|оцени\w*|перевір\w*|оціни\w*|sprawdź\w*|kontrol\w*)\b",
        re.I,
    )
    _POLITE_REQUEST = re.compile(
        r"\b(?:can|could|would|will)\s+you\b|\bplease\b|"
        r"\b(?:можешь|можете|сможешь|сможете|пожалуйста|будь\s+ласка|можеш|proszę|lütfen)\b|"
        r"(?:من\s+فضلك|부탁드립니다|부탁합니다|부탁해요|부탁해)",
        re.I,
    )
    _NEGATED_DESTRUCTIVE_RE = re.compile(
        r"(?:\b(?:not|never|don't|do\s+not|no\s+need\s+to|without)\s+(?:\w+\s+){0,2}(?:delete|remove|clean(?:up)?|prune|drop)\b"
        r"|\b(?:не|ніколи\s+не|никогда\s+не|без\s+того\s+чтобы)\s+(?:[^\W\d_]+\s+){0,2}(?:удаля\w*|удал\w*|очищ\w*|чист\w*|снос\w*|сбрас\w*|дроп\w*|видаля\w*|видал\w*|прибир\w*|стирай\w*)\b"
        r"|\b(?:no|nunca|jam[aá]s|sin)\s+(?:\w+\s+){0,2}(?:borr\w*|elimin\w*|quit\w*|limpi\w*)\b"
        r"|\b(?:nicht|niemals|nie|ohne)\s+(?:\w+\s+){0,2}(?:l[öo]sch\w*|entfern\w*|bereinig\w*|aufr[äa]um\w*)\b"
        r"|\b(?:l[öo]sch|entfern|bereinig|aufr[äa]um)\w*\s+(?:[^\s,;!?]+\s+){0,3}nicht\b"
        r"|\b(?:ne|n'|sans)\s+(?:pas\s+|jamais\s+)?(?:supprim\w*|effac\w*|nettoy\w*)\b"
        r"|\b(?:n[aã]o|nunca|jamais|sem)\s+(?:\w+\s+){0,2}(?:apag\w*|remov\w*|exclu\w*|limp\w*)\b"
        r"|\b(?:non|mai|senza)\s+(?:\w+\s+){0,2}(?:cancell\w*|elimin\w*|rimuov\w*|pulir\w*)\b"
        r"|\b(?:nie|nigdy\s+nie|bez)\s+(?:\w+\s+){0,2}(?:usuwa\w*|usu[nń]\w*|czy[sś][cć]\w*|wyczy[sś][cć]\w*|kasuj\w*|skasuj\w*)\b"
        r"|\b(?:silme\w*|kald[ıi]rma\w*|temizleme\w*)\b"
        r"|(?:不要|别|別|勿|无需|不用)[^\n。！？!?]{0,6}(?:删除|删掉|清理|清除|移除)"
        r"|(?:削除|消去|消さ|消す|クリーン|除去)[^\n。！？!?]{0,6}(?:しないで|するな|ない|せず|不要|禁止)"
        r"|(?:삭제|제거|지우|정리)[^\n!?]{0,8}(?:하지\s*마|하지\s*말|말고|않|마세요|금지)"
        r"|(?:لا|لن|لم|عدم|بدون)\s+(?:\S+\s+){0,2}(?:حذف|مسح|إزالة|ازالة|تنظيف|تحذف|تمسح|تزيل))",
        re.I,
    )
    _QUESTION_DEMOTABLE = frozenset(("CREATE", "REFACTOR", "UPDATE", "CLEAN", "CONFIG", "DEPLOY"))
    _SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|(?<=\?)")

    @classmethod
    def _sentences(cls, text: str) -> List[str]:
        return [s for s in cls._SENTENCE_SPLIT.split(text or "") if s and s.strip()]

    @classmethod
    def _is_question_sentence(cls, sentence: str) -> bool:
        s = sentence.strip()
        if cls._POLITE_REQUEST.search(s):
            return False  # "Can you add X?" is a request, not a question
        return (
            s.endswith("?")
            or bool(cls._QUESTION_LEAD.search(s))
            or bool(cls._RU_LI_PARTICLE.search(s))
        )

    @classmethod
    def _demote_question_action(cls, text: str, action: str, regex: Any) -> Tuple[str, Any]:
        """A mutating action matched only inside question sentences becomes
        AUDIT (check/verify/assess wording present) or EXPLAIN."""
        if action not in cls._QUESTION_DEMOTABLE or regex is None:
            return action, regex
        hit_sentences = [s for s in cls._sentences(text) if regex.search(s)]
        if not hit_sentences or not all(cls._is_question_sentence(s) for s in hit_sentences):
            return action, regex
        for name, rx in cls.ACTION_PATTERNS:
            if name == "AUDIT" and rx.search(text):
                return name, rx
        for name, rx in cls.ACTION_PATTERNS:
            if name == "EXPLAIN":
                return name, (rx if rx.search(text) else None)
        return "EXPLAIN", None

    @classmethod
    def _merely_mentioned(cls, text: str, target_file: str) -> bool:
        """True when the file is one item of an enumeration inside a question
        sentence ("check skill, agents.md, mcp and proxy?"): a mention, not
        the object of an edit."""
        esc = re.escape(target_file)
        enum_rx = re.compile(
            r"(?:,|\b(?:and|or|и|или|та|або|i|lub|ve|veya|y|o|und|oder|et|ou|e|و|أو)\b)\s*" + esc + r"|" + esc + r"\s*(?:,|\s(?:and|or|и|или|та|або|i|lub|ve|veya|y|o|und|oder|et|ou|e|و|أو)\b)",
            re.I,
        )
        return any(
            target_file in s and enum_rx.search(s)
            and (cls._is_question_sentence(s) or cls._REVIEW_LEAD.search(s))
            for s in cls._sentences(text)
        )

    DEFAULT_MIN_DISTILL_TOKENS = 100

    @classmethod
    def _get_min_distill_tokens(cls) -> int:
        """Loads minimum token threshold for LLM distillation from config or returns 100."""
        config_path = os.path.join(resolve_data_dir(), "config.json")
        if os.path.exists(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    conf = json.load(f)
                    if "llm_distill_min_tokens" in conf:
                        return int(conf["llm_distill_min_tokens"])
            except Exception as _ts_exc:
                _ts_record_swallowed('compactor', _ts_exc)
        return cls.DEFAULT_MIN_DISTILL_TOKENS

    _SYMBOL_STOPWORDS = {
        "in", "on", "at", "to", "of", "for", "with", "from", "by", "the", "a", "an",
        "is", "are", "was", "were", "be", "been", "being", "it", "this", "that",
        "and", "or", "not", "no", "do", "does", "did", "can", "will", "should", "must",
        "в", "на", "из", "с", "и", "или", "не", "для", "по", "к", "у", "о",
    }

    @classmethod
    def _symbol_ok(cls, cand: str, target_file: str) -> bool:
        return bool(cand) and cand != target_file and cand.lower() not in cls._SYMBOL_STOPWORDS

    @classmethod
    def extract_symbol(cls, text: str, target_file: str = "") -> str:
        """Extracts identifier/symbol name from text across supported languages."""
        for m in cls.SYMBOL_REGEX_KEYWORD.finditer(text):
            if cls._symbol_ok(m.group(1), target_file):
                return m.group(1)
        m_cjk_pre = cls.SYMBOL_REGEX_CJK_PREFIX.search(text)
        if m_cjk_pre and cls._symbol_ok(m_cjk_pre.group(1), target_file):
            return m_cjk_pre.group(1)
        m_cjk_suf = cls.SYMBOL_REGEX_CJK_SUFFIX.search(text)
        if m_cjk_suf and cls._symbol_ok(m_cjk_suf.group(1), target_file):
            return m_cjk_suf.group(1)
        m_backtick = cls.SYMBOL_REGEX_BACKTICK.search(text)
        if m_backtick and cls._symbol_ok(m_backtick.group(1), target_file):
            return m_backtick.group(1)
        m_call = cls.SYMBOL_REGEX_CALL.search(text)
        if m_call and cls._symbol_ok(m_call.group(1), target_file):
            return m_call.group(1)
        return ""

    HINT_MAX_WORDS = 12

    @staticmethod
    def _summarize_fenced_code(text: str) -> str:
        """One-line marker for code blocks in an intent hint (never in compact_text)."""
        blocks = re.findall(r"```[^\n`]*\n([\s\S]*?)```", text)
        if not blocks:
            return "[code]"
        lines = sum(len(b.splitlines()) for b in blocks)
        langs: List[str] = []
        for m in re.finditer(r"```([^\n`]*)", text):
            lang = m.group(1).strip().split()[0] if m.group(1).strip() else ""
            if lang and lang not in langs:
                langs.append(lang)
        label = ",".join(langs) if langs else "code"
        return f"[{label}: {lines} lines]"

    @classmethod
    def _build_hint(
        cls,
        raw_text: str,
        masked_text: str,
        protected_spans: Dict[str, str],
        action: str,
        target_file: str,
        symbol: str,
        traits: List[str],
        has_fenced_code: bool,
        matched_action_regex: Optional[re.Pattern] = None,
    ) -> str:
        """Deterministic intent hint for additive injection.

        Hooks append this to the conversation while the original prompt stays
        in context, so it may drop code/URLs and cap the intent clause. It is
        never used to replace a prompt (the proxy uses ``compact_text``).
        """
        text = masked_text
        if target_file:
            text = text.replace(target_file, " ")
        if symbol:
            text = re.sub(r"\b" + re.escape(symbol) + r"\b", " ", text)
        # Inline code carries identifiers; restore it. Fenced blocks and URLs stay masked.
        for tok, val in protected_spans.items():
            if "\n" not in val and not val.startswith(("http://", "https://")):
                text = text.replace(tok, f" {val} ")
        # A URL masked inside an inline span leaves the inner token behind.
        text = re.sub(r"__TSPH_\d+__", " ", text)
        for pattern in cls._stop_phrases_for(raw_text):
            text = re.sub(pattern, " ", text, flags=re.I)
        if matched_action_regex is not None:
            text = matched_action_regex.sub(" ", text)
        for regex, _tag in cls.TRAIT_MAPPINGS:
            text = regex.sub(" ", text)
        text = re.sub(r"[\.,:;\"'\(\)\[\]\{\}`\?¿¡！。，：；“”‘’「」『』、]", " ", text)
        words = re.sub(r"\s+", " ", text).strip().split()
        intent = " ".join(words[: cls.HINT_MAX_WORDS]).replace('"', "'")
        if has_fenced_code:
            marker = cls._summarize_fenced_code(raw_text)
            intent = f"{intent} {marker}".strip()
        parts = [action]
        if target_file:
            parts.append(target_file)
        if symbol:
            parts.append(symbol)
        if traits:
            parts.append(f"[{' '.join(traits)}]")
        if intent:
            parts.append(f'"{intent}"')
        return f"({' '.join(parts)})"

    @classmethod
    def compact(
        cls,
        raw_text: str,
        enable_distill: bool = False,
        min_distill_tokens: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Compresses input prompt via 3-Tier Architecture:
        - Tier 0: Pass-through for very short inputs (< 6 tokens)
        - Tier 1: Multilingual Regex Compactor (0ms, 0 external tokens) for inputs < 100 tokens
        - Tier 2: Managed Cloud Distiller (license-authenticated; BYOK Gemini/OpenAI/DeepSeek for self-hosted) for long/complex prompts (>= 100 tokens)
        """
        if not raw_text or not raw_text.strip():
            return {
                "original_text": raw_text or "",
                "compact_text": raw_text or "",
                "original_tokens": 0,
                "compact_tokens": 0,
                "saved_tokens": 0,
                "reduction_pct": 0.0,
                "action": "UNKNOWN",
                "target_file": "",
                "symbol": "",
                "traits": [],
                "hint_text": "",
                "tier": "PASS_THROUGH"
            }

        # Step 0: Local Secret Redaction (Stripe, AWS, JWT, DB URLs, Private Keys)
        scrubbed_text, secrets_scrubbed, _ = SecretRedactor.redact_text(raw_text)
        if secrets_scrubbed > 0:
            raw_text = scrubbed_text

        original_tokens = count_tokens(raw_text)

        # Tier 0: Short commands pass through
        if original_tokens < 6:
            return {
                "original_text": raw_text,
                "compact_text": raw_text.strip(),
                "original_tokens": original_tokens,
                "compact_tokens": original_tokens,
                "saved_tokens": 0,
                "reduction_pct": 0.0,
                "action": "RAW",
                "target_file": "",
                "symbol": "",
                "traits": [],
                "hint_text": "",
                "tier": "PASS_THROUGH"
            }

        # Synthetic harness/hook frames (<system-reminder>, [TokenSafe hook output])
        # must never be rewritten, stripped of brackets/punctuation, or scanned
        # for action/symbol/trait extraction; compact only the user's own text.
        from tokensafe.injection_frame import split_synthetic_frames
        segments = split_synthetic_frames(raw_text)
        if any(is_syn for is_syn, _ in segments):
            user_indices = [i for i, (is_syn, ch) in enumerate(segments) if not is_syn and ch.strip()]
            if not user_indices:
                return {
                    "original_text": raw_text,
                    "compact_text": raw_text,
                    "original_tokens": original_tokens,
                    "compact_tokens": original_tokens,
                    "saved_tokens": 0,
                    "reduction_pct": 0.0,
                    "action": "RAW",
                    "target_file": "",
                    "symbol": "",
                    "traits": [],
                    "hint_text": "",
                    "tier": "PASS_THROUGH",
                }
            out_chunks: List[str] = []
            sub_results: List[Dict[str, Any]] = []
            for is_syn, chunk in segments:
                if is_syn or not chunk.strip():
                    out_chunks.append(chunk)
                    continue
                lead_len = len(chunk) - len(chunk.lstrip())
                trail_len = len(chunk) - len(chunk.rstrip())
                lead = chunk[:lead_len]
                trail = chunk[len(chunk) - trail_len:] if trail_len else ""
                core = chunk.strip()
                sub = cls.compact(core, enable_distill=enable_distill, min_distill_tokens=min_distill_tokens)
                sub_results.append(sub)
                out_chunks.append(f"{lead}{sub['compact_text']}{trail}")
            compact_expr = "".join(out_chunks)
            compact_tokens = count_tokens(compact_expr)
            if compact_tokens >= original_tokens:
                compact_expr = raw_text
                compact_tokens = original_tokens
            saved = max(0, original_tokens - compact_tokens)
            pct = (saved / original_tokens * 100.0) if original_tokens > 0 else 0.0
            primary = next((r for r in sub_results if r["saved_tokens"] > 0), sub_results[-1])
            return {
                "original_text": raw_text,
                "compact_text": compact_expr,
                "original_tokens": original_tokens,
                "compact_tokens": compact_tokens,
                "saved_tokens": saved,
                "reduction_pct": round(pct, 1),
                "action": primary["action"],
                "target_file": primary["target_file"],
                "symbol": primary["symbol"],
                "traits": primary["traits"],
                "hint_text": primary.get("hint_text", ""),
                "hint_tokens": primary.get("hint_tokens", 0),
                "tier": primary["tier"],
            }
        # cloud distillation was retired; everyone else keeps the local tiers).
        # Exclusive to paid tiers (solo/team/enterprise); guest and community-free
        # are hard-off — explicit paid set, not a != "free" string check.
        min_distill = min_distill_tokens if min_distill_tokens is not None else cls._get_min_distill_tokens()
        if enable_distill and original_tokens >= min_distill:
            active_tier, _ = LicenseManager.get_active_license()
            byok_enabled = active_tier in UniversalDistiller.PAID_TIERS and UniversalDistiller.is_self_hosted()
            if byok_enabled:
                distilled = UniversalDistiller.distill(raw_text)
                if distilled:
                    dist_tokens = count_tokens(distilled)
                    if dist_tokens < original_tokens:
                        saved = original_tokens - dist_tokens
                        pct = (saved / original_tokens * 100.0)

                        # Extract action from S-Expression: e.g. "(DEBUG ..."
                        act_match = re.match(r"^\(([A-Z]+)", distilled)
                        action = act_match.group(1) if act_match else "TASK"

                        # Extract file if present
                        files = cls.FILE_REGEX.findall(distilled)
                        target_file = cls._trim_path_noise(files[0]) if files else ""
                        # Path-fidelity anchor: the distiller LLM occasionally
                        # mangles or drops the file path; the ORIGINAL prompt is
                        # ground truth. If the distilled target does not appear
                        # verbatim in the source prompt, prefer the original's
                        # own first file match (deterministic, no LLM trust).
                        orig_files = cls.FILE_REGEX.findall(raw_text)
                        if orig_files:
                            orig_first = cls._trim_path_noise(orig_files[0])
                            if not target_file:
                                target_file = orig_first
                            elif target_file != orig_first and orig_first.endswith(target_file):
                                # Partial path: the LLM dropped leading segments
                                # ('lib/x.py' for 'activesupport/lib/x.py') —
                                # upgrade to the full original path (QA sweep:
                                # rails/linkswift).
                                target_file = orig_first

                        # Extract symbol
                        symbol = cls.extract_symbol(raw_text, target_file)

                        # Extract traits from S-Expression header (before quoted minimal_intent)
                        trait_match = re.search(r'^\([A-Z]+(?:\s+[^\[\]"]+)?\s+\[(.*?)\]', distilled)
                        traits = trait_match.group(1).split() if trait_match else []

                        return {
                            "original_text": raw_text,
                            "compact_text": distilled,
                            "original_tokens": original_tokens,
                            "compact_tokens": dist_tokens,
                            "saved_tokens": saved,
                            "reduction_pct": round(pct, 1),
                            "action": action,
                            "target_file": target_file,
                            "symbol": symbol,
                            "traits": traits,
                            "hint_text": distilled,
                            "tier": "DISTILLER"
                        }

        # Tier 1: Multilingual Local Regex Compactor
        # Skip destructive regex rewriting when fenced code blocks dominate, and mask URLs /
        # inline code spans before matching FILE_REGEX or punctuation stripping.
        has_fenced_code = "```" in raw_text
        protected_spans: Dict[str, str] = {}

        def _mask_span(m: re.Match) -> str:
            tok = f"__TSPH_{len(protected_spans)}__"
            protected_spans[tok] = m.group(0)
            return tok

        url_free = re.sub(r"https?://[^\s<>'\"`]+", _mask_span, raw_text)
        code_free = re.sub(r"```[\s\S]*?```|`[^`\n]+`", _mask_span, url_free)

        files = cls.FILE_REGEX.findall(url_free)
        target_file = cls._trim_path_noise(files[0]) if files else ""

        action = "TASK"
        matched_action_regex = None
        # A negated destructive verb is not an instruction ("do NOT delete", "no borres",
        # "lösche ... nicht", "ne supprime pas", "silme", "不要删除", "削除しないで", "삭제하지 마", "لا تحذف"):
        # leaving it to ACTION_PATTERNS compiled the prompt to CLEAN and dropped the real request.
        negated_destructive = cls._NEGATED_DESTRUCTIVE_RE.search(raw_text) is not None
        candidates: List[Tuple[int, str, re.Pattern]] = []
        for idx, (act_name, regex) in enumerate(cls.ACTION_PATTERNS):
            if act_name == "CLEAN" and negated_destructive:
                continue
            m = regex.search(raw_text)
            if m:
                candidates.append((idx, act_name, m.start(), regex))
        if candidates:
            # Prefer an explicit AUDIT verb over an incidental DEBUG noun (e.g. "ошибки", "bugs")
            # when the audit action appears earlier in the prompt.
            chosen = candidates[0]
            if chosen[1] == "DEBUG":
                for c in candidates[1:]:
                    if c[1] == "AUDIT" and c[2] < chosen[2]:
                        chosen = c
                        break
            action = chosen[1]
            matched_action_regex = chosen[3]
        action, matched_action_regex = cls._demote_question_action(raw_text, action, matched_action_regex)
        if action == "TASK" and any(cls._is_question_sentence(s) for s in cls._sentences(raw_text)):
            action = "EXPLAIN"  # an unclassified question asks for an answer
        if target_file and action in ("AUDIT", "EXPLAIN") and cls._merely_mentioned(raw_text, target_file):
            target_file = ""

        traits = []
        for regex, tag in cls.TRAIT_MAPPINGS:
            if regex.search(raw_text):
                if tag not in traits:
                    traits.append(tag)

        symbol = cls.extract_symbol(raw_text, target_file)

        if has_fenced_code:
            # Keep fenced code verbatim by skipping Tier 1 word/punctuation mangling
            delta = raw_text.strip()
        else:
            delta = url_free
            if target_file:
                delta = delta.replace(target_file, " ")
            if symbol:
                delta = re.sub(r"\b" + re.escape(symbol) + r"\b", " ", delta)
                delta = delta.replace(f"`{symbol}`", " ")

            # Protect remaining secondary filenames and inline backtick code spans
            delta = re.sub(r"`[^`\n]+`", _mask_span, delta)
            # A file that is not the target (dropped as a mere mention) still
            # needs protection from the punctuation pass ('agents.md' -> 'agents md').
            for extra_f in (files[1:] if target_file else files):
                if extra_f and extra_f in delta:
                    tok = f"__TSPH_{len(protected_spans)}__"
                    protected_spans[tok] = extra_f
                    delta = delta.replace(extra_f, tok)

            for pattern in cls._stop_phrases_for(raw_text):
                delta = re.sub(pattern, " ", delta, flags=re.I)

            # Strip only the matched primary action word so secondary intents ("Fix error") survive
            if matched_action_regex is not None:
                delta = matched_action_regex.sub(" ", delta)

            for regex, _ in cls.TRAIT_MAPPINGS:
                delta = regex.sub(" ", delta)

            delta = re.sub(r"[\.,:;\"'\(\)\[\]\{\}`\?¿¡؟،؛！。，：；“”‘’「」『』、]", " ", delta)
            for tok, orig_val in protected_spans.items():
                delta = delta.replace(tok, orig_val)
            delta = re.sub(r"\s+", " ", delta).strip()

        parts = [action]
        if target_file:
            parts.append(target_file)
        if symbol:
            parts.append(symbol)
        if traits:
            parts.append(f"[{' '.join(traits)}]")
        if delta and len(delta) > 2 and not has_fenced_code:
            parts.append(f'"{delta}"')

        compact_expr = raw_text.strip() if has_fenced_code else f"({' '.join(parts)})"
        compact_tokens = count_tokens(compact_expr)

        if compact_tokens > original_tokens:
            compact_expr = raw_text.strip()
            compact_tokens = original_tokens

        hint_expr = cls._build_hint(
            raw_text, code_free, protected_spans, action, target_file, symbol, traits,
            has_fenced_code, matched_action_regex,
        )
        # Local-only cache: replay an exact/template hit, then learn from this
        # compilation on its second sighting. No L3, no provider call.
        try:
            from tokensafe.distiller_cache import DistillationCache
            cached_hint = DistillationCache.get(raw_text, allow_l3=False)
            if (cached_hint and cached_hint.startswith("(")
                    and count_tokens(cached_hint) < count_tokens(hint_expr)):
                hint_expr = cached_hint
            # Never let the additive hint be worse than the safe compaction.
            if not has_fenced_code and compact_tokens <= count_tokens(hint_expr):
                hint_expr = compact_expr
            if not has_fenced_code:
                DistillationCache.learn_local(raw_text, hint_expr)
        except Exception as _ts_exc:
            _ts_record_swallowed('compactor', _ts_exc)

        # A hint must be a real S-expression and worth at least one line:
        # otherwise hooks inject nothing (no hidden token growth).
        if not hint_expr.startswith("("):
            hint_expr = ""
        hint_tokens = count_tokens(hint_expr) if hint_expr else 0
        if hint_expr and original_tokens - hint_tokens < 5:
            hint_expr = ""
            hint_tokens = 0

        saved = max(0, original_tokens - compact_tokens)
        pct = (saved / original_tokens * 100.0) if original_tokens > 0 else 0.0

        return {
            "original_text": raw_text,
            "compact_text": compact_expr,
            "original_tokens": original_tokens,
            "compact_tokens": compact_tokens,
            "saved_tokens": saved,
            "reduction_pct": round(pct, 1),
            "action": action,
            "target_file": target_file,
            "symbol": symbol,
            "traits": traits,
            "hint_text": hint_expr,
            "hint_tokens": hint_tokens,
            "tier": "REGEX"
        }
