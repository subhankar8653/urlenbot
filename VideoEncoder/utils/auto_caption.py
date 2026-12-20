"""
Auto Caption Generator
Filename se anime name detect karo, metadata se quality/language.
Format: AnimeName S02E06 in Hindi 1080p [@SBANIME].mp4
"""
import re
import subprocess
import json
import os


# Hardcoded default blacklist — words/tags that get stripped from anime name
# no matter what, regardless of where they appear in the filename (start,
# middle, brackets, or bare). Users can add more via /blacklist.
DEFAULT_BLACKLIST = ["RareToonsIndia"]

LANG_MAP = {
    'hin': 'Hindi', 'jpn': 'Japanese', 'eng': 'English',
    'tel': 'Telugu', 'tam': 'Tamil', 'ben': 'Bengali',
    'mal': 'Malayalam', 'kan': 'Kannada', 'mar': 'Marathi',
    'por': 'Portuguese', 'spa': 'Spanish', 'fre': 'French',
    'ger': 'German', 'kor': 'Korean', 'chi': 'Chinese',
    'ara': 'Arabic', 'rus': 'Russian', 'dut': 'Dutch',
    'ita': 'Italian', 'zho': 'Chinese', 'ind': 'Indonesian',
}

# Sirf yeh exact words brackets mein milein toh language maano
LANG_WORDS = {
    'hindi': 'Hindi', 'japanese': 'Japanese', 'english': 'English',
    'telugu': 'Telugu', 'tamil': 'Tamil', 'bengali': 'Bengali',
    'malayalam': 'Malayalam', 'kannada': 'Kannada', 'marathi': 'Marathi',
    'portuguese': 'Portuguese', 'spanish': 'Spanish', 'french': 'French',
    'german': 'German', 'korean': 'Korean', 'chinese': 'Chinese',
    'arabic': 'Arabic', 'russian': 'Russian', 'dutch': 'Dutch',
    'italian': 'Italian', 'indonesian': 'Indonesian',
    'dual audio': 'Dual Audio', 'dual': 'Dual Audio',
    'multi audio': 'Multi Audio', 'multi': 'Multi Audio',
    'hin': 'Hindi', 'jpn': 'Japanese', 'eng': 'English',
}

QUALITY_MAP = {
    '3840': '2160p', '1920': '1080p', '1280': '720p',
    '854': '480p', '848': '480p', '640': '360p',
}

# Matches an already-baked-in "in Japanese" / "in Hindi + English" phrase
# that a PREVIOUS auto-caption pass added to the filename. Without this,
# re-processing an already-captioned file duplicates the language tag
# (".. in Japanese in Japanese 720p ..") because the plain-text phrase
# isn't in brackets and survives into anime_name, then gets appended again.
_LANG_ALTS = sorted(set(LANG_WORDS.values()), key=len, reverse=True)
_IN_LANG_RE = re.compile(
    r'\bin\s+(?:' + '|'.join(re.escape(l) for l in _LANG_ALTS) + r')'
    r'(?:\s*\+\s*(?:' + '|'.join(re.escape(l) for l in _LANG_ALTS) + r'))*\b',
    re.IGNORECASE
)


def strip_blacklist(text, blacklist=None):
    """
    Blacklist ke words filename/caption se hata do — chahe woh kahin bhi ho
    (start, middle, end, brackets ke andar ya bina brackets ke bare text).
    Case-insensitive. Bracket wrapper bhi saath mein hata di jaati hai
    agar blacklist word akela hi bracket ke andar ho, e.g. "[RareToonsIndia]".
    """
    words = list(DEFAULT_BLACKLIST)
    if blacklist:
        for w in blacklist:
            if w and w.lower() not in [x.lower() for x in words]:
                words.append(w)

    for word in words:
        if not word:
            continue
        esc = re.escape(word.strip())
        if not esc:
            continue
        # 1. Bracket-wrapped occurrence: [RareToonsIndia] / (RareToonsIndia)
        text = re.sub(r'[\[\(]\s*' + esc + r'\s*[\]\)]', '', text, flags=re.IGNORECASE)
        # 2. Bare occurrence anywhere (word boundary-ish, works with spaces/dots/dashes/underscores)
        text = re.sub(esc, '', text, flags=re.IGNORECASE)

    text = re.sub(r'\s+', ' ', text).strip(' .-_')
    return text


def get_media_metadata(filepath):
    """FFprobe se file ka metadata nikalo"""
    try:
        cmd = [
            'ffprobe', '-v', 'quiet',
            '-print_format', 'json',
            '-show_streams', '-show_format',
            filepath
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout)
    except Exception:
        return {}


def _is_language_bracket(content):
    """
    Check karo kya bracket ka content sirf language word hai.
    [Hindi]           -> True
    [Rare ToonsIndia] -> False  (group name hai)
    [Dual Audio]      -> True
    [SubsPlease]      -> False
    """
    c = content.strip().lower()
    if c in LANG_WORDS:
        return True
    words = c.split()
    if len(words) == 1 and words[0] in LANG_WORDS:
        return True
    return False


def detect_language_from_filename(filename):
    """
    Filename ke brackets se SIRF language words detect karo.
    [Hindi]           -> ['Hindi']
    [Rare ToonsIndia] -> []   (group name, skip)
    [Dual Audio]      -> ['Dual Audio']
    """
    langs = []
    name = os.path.splitext(os.path.basename(filename))[0]

    bracket_contents = re.findall(r'[\[\(]([^\]\)]+)[\]\)]', name)
    for content in bracket_contents:
        if _is_language_bracket(content):
            c = content.strip().lower()
            lang_name = LANG_WORDS.get(c)
            if not lang_name:
                for word in c.split():
                    if word in LANG_WORDS:
                        lang_name = LANG_WORDS[word]
                        break
            if lang_name and lang_name not in langs:
                langs.append(lang_name)

    return langs


def detect_language_from_metadata(metadata):
    """
    Audio stream se language detect karo.
    SIRF 'language' field use karo - title tag ignore karo
    (title mein 'Visit - RareToonsIndia' jaisi garbage hoti hai)
    """
    streams = metadata.get('streams', [])
    langs = []
    for s in streams:
        if s.get('codec_type') == 'audio':
            # SIRF language code field use karo, title NAHI
            lang_code = s.get('tags', {}).get('language', '').strip().lower()
            if lang_code and lang_code in LANG_MAP:
                lang_name = LANG_MAP[lang_code]
                if lang_name not in langs:
                    langs.append(lang_name)
    return langs


def detect_language(filename, metadata):
    """
    Priority:
    1. Filename brackets [Hindi], (Dual Audio)
    2. Metadata audio stream 'language' field (NOT title)
    """
    # 1. Filename se
    langs = detect_language_from_filename(filename)
    if langs:
        return langs

    # 2. Metadata audio language code se
    langs = detect_language_from_metadata(metadata)
    if langs:
        return langs

    return langs


def detect_quality_from_metadata(metadata):
    """
    ffprobe metadata se actual video quality detect karo.
    Width/Height se - title tag IGNORE karo.
    """
    streams = metadata.get('streams', [])
    for s in streams:
        if s.get('codec_type') == 'video':
            height = str(s.get('height', ''))
            width = str(s.get('width', ''))
            # Height se detect (most reliable)
            if height in ['2160', '1080', '720', '576', '480', '360', '240']:
                return f'{height}p'
            # Width se fallback
            if width in QUALITY_MAP:
                return QUALITY_MAP[width]
    return None


def detect_quality(metadata, current_resolution=None):
    """
    Quality detect karo.
    - OG ya None: ffprobe se actual quality nikalo
    - Encode resolution (720, 1080 etc): use karo as-is
    """
    if current_resolution and current_resolution != 'OG':
        # Encode kiya gaya resolution use karo
        res_map = {
            '2160': '2160p', '1080': '1080p', '720': '720p',
            '576': '576p', '480': '480p', '360': '360p',
        }
        return res_map.get(str(current_resolution), f'{current_resolution}p')

    # OG ya None: metadata se actual quality detect karo
    return detect_quality_from_metadata(metadata)


# "E01" / "Ep 5" / "Episode 12" — standalone episode marker (SxxEyy alag handle hota hai)
_EP_MARK_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:(?:Episode|Ep)\.?\s*0*(\d{1,4})|E0*(\d{1,4}))(?![A-Za-z0-9])',
    re.IGNORECASE,
)
# "S2" / "Season 2" — standalone season marker
_SEASON_MARK_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:Season\s*0*(\d{1,2})|S0*(\d{1,2}))(?![A-Za-z0-9])',
    re.IGNORECASE,
)


def extract_anime_info(filename, metadata, blacklist=None):
    """
    Anime name HAMESHA filename se lo.
    Metadata title IGNORE - woh group ka promo text ho sakta hai.

    blacklist: extra words (site names, uploader tags) jo user ne
    /blacklist se add kiye hain — inhe bhi hata denge, kahin bhi hon.
    """
    name = os.path.splitext(os.path.basename(filename))[0]

    # Step -2: Underscores ko space treat karo (anime filenames mein '_'
    # usually space ka substitute hota hai — "AnimeName_360P_SD" jaisa).
    # Isse aage quality/word-boundary regexes sahi se match karte hain.
    name = name.replace('_', ' ')
    name = re.sub(r'\s+', ' ', name).strip()

    # Step -1: Blacklisted words/tags hata do (RareToonsIndia jaise site
    # names) — chahe woh kahin bhi hon, bracket ke andar ya bare text.
    name = strip_blacklist(name, blacklist)

    # Step 0: Agar naam mein pehle se hi "in Japanese" jaisa plain-text
    # language phrase baked-in hai (previous auto-caption run se), usse
    # yahin hata do — warna niche language dobara detect hoke duplicate
    # ho jaayega ("in Japanese in Japanese").
    name = _IN_LANG_RE.sub('', name).strip()

    # Step 1: Starting group tag remove [SubsPlease], [Erai-raws] etc
    name = re.sub(r'^\[[^\]]+\]', '', name).strip()

    # Step 2: [@Channel] tags remove
    name = re.sub(r'\[@[^\]]+\]', '', name).strip()

    # Step 3: Language brackets remove - SIRF wahi jo actual language ho
    def remove_lang_brackets(text):
        text = re.sub(
            r'\[([^\]]+)\]',
            lambda m: '' if _is_language_bracket(m.group(1)) else m.group(0),
            text
        )
        text = re.sub(
            r'\(([^\)]+)\)',
            lambda m: '' if _is_language_bracket(m.group(1)) else m.group(0),
            text
        )
        return text.strip()

    name = remove_lang_brackets(name)

    # Step 3b: Koi bhi baaki bacha hua [...] square-bracket group — yeh
    # almost hamesha ek uploader/site/group tag hota hai (e.g.
    # "[RareToonsIndia]", "[ToonWorld4All]"), chahe woh naam ke beech
    # mein hi kyun na ho (sirf start/end tak limited nahi). Round
    # brackets ()  ko chhedte nahi — woh usually year "(2025)" jaisi
    # useful info rakhte hain.
    name = re.sub(r'\[[^\]]*\]', '', name)
    name = re.sub(r'\s+', ' ', name).strip()

    # Step 4: Season/Episode detect
    season = None
    episode = None

    m = re.search(r'[Ss](\d+)[Ee](\d+)', name)
    if m:
        season = int(m.group(1))
        episode = int(m.group(2))
        anime_name = name[:m.start()].strip(' .-_')
    else:
        # Alag-alag season / episode markers: "JoJo S2 - Stardust Crusaders E01 - Hindi",
        # "Show Season 2 Episode 5", "One Piece E1015". Episode marker se pehle ka hissa
        # anime naam; usme se season marker hata ke season alag nikalo.
        m_ep = _EP_MARK_RE.search(name)
        head = name[:m_ep.start()] if m_ep else ''
        if m_ep and head.strip(' .-_'):
            episode = int(m_ep.group(1) or m_ep.group(2))
            m_s = _SEASON_MARK_RE.search(head)
            if m_s:
                season = int(m_s.group(1) or m_s.group(2))
                head = head[:m_s.start()] + ' ' + head[m_s.end():]
            anime_name = re.sub(r'\s+', ' ', head).strip(' .-_')
            anime_name = re.sub(r'\s-\s(?:-\s)+', ' - ', anime_name)
        else:
            # 2-4 digit episode numbers support (e.g. E06, E106, _06_, _106_)
            m = re.search(r'[\s\-_](\d{2,4})[\s\-_\.]', name)
            if m:
                episode = int(m.group(1))
                anime_name = name[:m.start()].strip(' .-_')
            else:
                anime_name = name

    # Step 4b: Episode PEHLE wala format — "Ep-09 S1 Magical Explorer", "Episode 12 Show Name"
    # (upar ka parser isme anime naam "Ep" bana deta tha). Sirf tab jab naam Ep/Episode+number se shuru ho
    # aur uske baad asli title bacha ho.
    m_lead = re.match(
        r'^(?:Episode|Ep)\.?[\s\-_]*0*(\d{1,4})(?:v\d)?[\s\-_]+(?:S0*(\d{1,2})(?![A-Za-z0-9])[\s\-_]*)?(.+)$',
        name, flags=re.IGNORECASE)
    if m_lead:
        _lead_name = m_lead.group(3).strip(' .-_')
        if _lead_name and not re.fullmatch(r'[\d\s.\-_]+', _lead_name) \
                and not re.match(r'(?:S\d+E\d+|E\d+)\b', _lead_name, re.IGNORECASE):
            episode = int(m_lead.group(1))
            season = int(m_lead.group(2)) if m_lead.group(2) else None
            anime_name = _lead_name

    # Step 5: Remaining group brackets remove from end
    anime_name = re.sub(r'\[[^\]]+\]\s*$', '', anime_name).strip()
    anime_name = re.sub(r'\([^\)]+\)\s*$', '', anime_name).strip()

    # Step 6: Quality/source tags naam se remove.
    # 360p/240p/144p bhi cover karo (word-boundary safe hai kyunki
    # underscores upar hi space mein convert ho chuke).
    anime_name = re.sub(
        r'\b(2160p|1080p|720p|480p|360p|240p|144p|4K|8K|FHD|UHD|HDRip|'
        r'BluRay|BDRip|BRRip|DVDRip|WEB-?DL|WEBRip|HEVC|x264|x265|'
        r'H\.?264|H\.?265)\b',
        '', anime_name, flags=re.IGNORECASE
    )
    # Bare "HD"/"SD" quality tags — sirf tab remove karo jab woh title ke
    # SHURU mein na hon (kuch anime titles literally "SD Gundam..." se
    # shuru hote hain — waha "SD" naam ka hissa hai, quality tag nahi).
    anime_name = re.sub(
        r'(?<!^)\b(HD|SD)\b',
        '', anime_name, flags=re.IGNORECASE
    )
    anime_name = re.sub(r'\s+', ' ', anime_name).strip(' .-_')

    return anime_name, season, episode


def build_auto_caption(filepath, resolution=None, channel='@SBANIME', override_filename=None,
                        has_eng_sub=False, blacklist=None):
    """
    Format: AnimeName S02E06 in Hindi 1080p [@SBANIME].mp4
            AnimeName S02E06 in Hindi 1080p [@SBANIME] Esub.mp4  (has_eng_sub=True)

    resolution:
      - None / 'OG' : ffprobe se actual quality detect karo
      - '720','1080' : encode ki gai quality use karo

    override_filename:
      - Cleaned naam pass karo (garbage remove karne ke baad)
      - Language detect ke liye actual filepath bhi use hoga

    has_eng_sub:
      - True ho toh caption ke end mein 'Esub' add hoga (extension se pehle)

    blacklist:
      - Extra words (list[str]) jo user ke /blacklist se aaye hain — inhe
        DEFAULT_BLACKLIST ke saath merge karke anime name se hata denge.
    """
    metadata = get_media_metadata(filepath)
    # override_filename diya toh usse parse karo, warna actual file ka naam
    filename = override_filename if override_filename else os.path.basename(filepath)
    # Extension strip karo pehle (double .mp4 problem fix)
    base_filename = os.path.splitext(filename)[0]

    anime_name, season, episode = extract_anime_info(filename, metadata, blacklist=blacklist)
    quality = detect_quality(metadata, resolution)
    # Language detect: pehle override_filename se, phir actual filepath se
    langs = detect_language(filename, metadata)
    if not langs:
        langs = detect_language(os.path.basename(filepath), metadata)

    parts = []

    # 1. Anime Name — agar empty toh filename use karo (fallback)
    name_part = anime_name.strip() if anime_name else base_filename
    if name_part:
        parts.append(name_part)

    # 2. S02E06 / E06 — 3+ digit episodes ke liye zero-pad mat karo
    if season and episode:
        ep_str = f'{episode:02d}' if episode < 100 else str(episode)
        parts.append(f'S{season:02d}E{ep_str}')
    elif episode:
        ep_str = f'{episode:02d}' if episode < 100 else str(episode)
        parts.append(f'E{ep_str}')

    # 3. in Hindi
    if langs:
        parts.append(f'in {" + ".join(langs)}')

    # 4. 1080p (bina brackets)
    if quality:
        parts.append(quality)

    # 5. [@SBANIME]
    parts.append(f'[{channel}]')

    caption = ' '.join(parts)
    # 6. Esub suffix (eng sub only ON tha aur eng sub mili thi)
    # Format: AnimeName S01E04 in Hindi 480p [@SBANIME] Esub.mp4
    if has_eng_sub:
        caption += ' Esub'
    # Ensure ends with .mp4 (sirf ek baar)
    if not caption.endswith('.mp4'):
        caption += '.mp4'
    return caption


def get_caption_data(original_caption, filepath, resolution=None, channel='@SBANIME', blacklist=None):
    """smart_caption() jaisa hi cleaning + parsing pipeline chalata hai, lekin
    ek joined string ki jagah STRUCTURED dict deta hai:
    {anime_name, season, episode, quality, audio, main_channel}.
    Isse caption_style engine (10 styled templates) ke saath use kiya ja
    sakta hai un jagahon pe jahan pehle sirf plain build_auto_caption()
    string use hota tha (e.g. /upload, /url — utils/uploads/telegram.py).
    'genres' is dict mein nahi hai — woh caption_style.lookup_genres() se
    alag se (async) laayi jaati hai.
    """
    raw = (original_caption or '').strip()
    if not raw:
        raw = os.path.basename(filepath)
    raw_base = re.sub(r'\.(mp4|mkv|avi|mov|flv|wmv|ts|m4v|webm)$', '', raw, flags=re.IGNORECASE).strip()
    cleaned = clean_caption(raw_base)
    filename = (cleaned + '.mp4') if cleaned else os.path.basename(filepath)
    base_filename = os.path.splitext(filename)[0]

    metadata = get_media_metadata(filepath)
    anime_name, season, episode = extract_anime_info(filename, metadata, blacklist=blacklist)
    quality = detect_quality(metadata, resolution)
    langs = detect_language(filename, metadata)
    if not langs:
        langs = detect_language(os.path.basename(filepath), metadata)

    return {
        "anime_name": (anime_name.strip() if anime_name else base_filename) or base_filename,
        "season": season or 1,
        "episode": episode or 0,
        "quality": quality or "—",
        "audio": " + ".join(langs) if langs else "—",
        "main_channel": channel,
    }


def clean_caption(caption):
    """
    Original caption/filename se sab garbage remove karo:
    - URLs / hyperlinks  →  hata do
    - [GroupName.com] / [HindiAnimeZone.com] jaise site tags  →  hata do
    - [@Channel] tags  →  hata do  (hum apna lagaenge)
    - Trailing junk suffixes: _hindiaudio_meta, _Esub, _hindiaudio, etc.
    - Codec tags jo naam mein ghus jaate hain: x264, x265, WEB-DL, HEVC, HDRip, BluRay
    - Extra whitespace / dots / dashes clean karo
    """
    text = caption.strip()

    # 1. URLs hata do  (http/https/www se shuru hone wale)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'www\.\S+', '', text)

    # 2. Site-name brackets hata do: [HindiAnimeZone.com], (AnimeKaizoku.com) etc.
    #    Pehchaan: bracket ke andar dot ke saath koi bhi word (domain pattern)
    text = re.sub(r'[\[\(][^\]\)]*\.[a-zA-Z]{2,6}[^\]\)]*[\]\)]', '', text)

    # 3. [@ChannelName] hata do — hum apna lagaenge
    text = re.sub(r'\[@[^\]]+\]', '', text)

    # 4. Trailing garbage suffixes hata do (extension se pehle)
    #    Pattern: _hindiaudio_meta, _Esub, _hindiaudio, _dual, _sub, _dubbed, etc.
    #    Yeh usually extension ke bilkul pehle aate hain
    JUNK_SUFFIXES = [
        r'_?hindiaudio_?meta', r'_?Esub', r'_?esub',
        r'_?hindiaudio', r'_?hindi_?audio',
        r'_?dual_?audio', r'_?dualaudio',
        r'_?multi_?audio', r'_?dubbed',
        r'_?subbed', r'_?sub',
        r'_?meta', r'_?extras?',
    ]
    junk_pattern = r'(' + '|'.join(JUNK_SUFFIXES) + r')+(\.(mp4|mkv|avi|mov|flv|wmv|ts|m4v|webm))?$'
    text = re.sub(junk_pattern, '', text, flags=re.IGNORECASE).strip()

    # 5. Inline codec/source tags hata do (naam ke beech se)
    #    WEB-DL, x264, x265, HEVC, HDRip, BluRay, BRRip, DVDRip, AMZN, NF etc.
    CODEC_TAGS = [
        r'\bWEB-?DL\b', r'\bBluRay\b', r'\bBDRip\b', r'\bBRRip\b',
        r'\bHDRip\b', r'\bDVDRip\b', r'\bHEVC\b', r'\bx265\b', r'\bx264\b',
        r'\bH\.?264\b', r'\bH\.?265\b', r'\bAAC\b', r'\bDD5\.1\b',
        r'\bAVC\b', r'\bAMZN\b', r'\bNF\b', r'\bHDTV\b', r'\bWEBRip\b',
        r'\bDual\s*Audio\b', r'\bDual\b(?!\s+\w+\s+\w)',  # 'Dual' standalone
    ]
    for tag in CODEC_TAGS:
        text = re.sub(tag, '', text, flags=re.IGNORECASE)

    # 6. Multiple spaces / dots / dashes clean karo
    text = re.sub(r'[ \t]{2,}', ' ', text)
    text = re.sub(r'\s*[-–]\s*$', '', text)
    text = text.strip(' .-_')

    return text


def smart_caption(original_caption, filepath, resolution=None, channel='@SBANIME', has_eng_sub=False,
                   blacklist=None):
    """
    Har case mein clean auto-caption banao.

    Strategy:
    1. Original caption/filename se garbage hata do (links, group tags, junk suffixes)
    2. Cleaned text ko filename ki tarah treat karo
    3. build_auto_caption() se proper format mein caption banao:
       AnimeName S02E01 in Hindi 480p [@SBANIME].mp4
       AnimeName S02E01 in Hindi 480p [@SBANIME] Esub.mp4  (has_eng_sub=True)

    has_eng_sub: True ho toh caption ke end mein 'Esub' add hoga
    blacklist: extra words jo user ke /blacklist se aaye hain (DEFAULT_BLACKLIST
               ke upar merge honge) — build_auto_caption() ko pass ho jaayenge.
    """
    # Source: original caption hai toh use karo, warna actual filename
    raw = (original_caption or '').strip()
    if not raw:
        raw = os.path.basename(filepath)

    # Extension hata do pehle (agar hai)
    raw_base = re.sub(r'\.(mp4|mkv|avi|mov|flv|wmv|ts|m4v|webm)$', '', raw, flags=re.IGNORECASE).strip()

    # Garbage clean karo
    cleaned = clean_caption(raw_base)

    # Agar cleaning ke baad kuch meaningful bacha toh
    # ek temporary filename banao aur build_auto_caption() chalao
    if cleaned:
        # Temp filename: cleaned text + .mp4
        # build_auto_caption() isko parse karega anime name, S/E, language ke liye
        temp_filename = cleaned + '.mp4'
    else:
        # Kuch nahi bacha — seedha original filepath se banao
        temp_filename = os.path.basename(filepath)

    # Ab build_auto_caption() chalao — yeh metadata se language/quality detect karega
    return build_auto_caption(
        filepath=filepath,
        resolution=resolution,
        channel=channel,
        override_filename=temp_filename,   # cleaned naam pass karo
        has_eng_sub=has_eng_sub,
        blacklist=blacklist,
    )


# ───────────────────────── Fan-dub (/sync) caption ─────────────────────────
# Format:  Magical Explorer S01E09 480p x264 (Hindi Fan Dub) ESub [@SBANIME]
# Original ka naam kaisa bhi ho — "[𝐀ɴɪᴍᴇ 𝐅ᴜʀʏ] [S-01] [EP-09] Magical Explorer [480p] [Dual Audio].mp4",
# "Show S01E09 720p.mkv", "Ep-09 S1 Show [Sub] [480p].mkv" — season/episode/title nikaalta hai.
_FANCY_CH = re.compile('[\U0001D400-\U0001D7FF\u0299\u026a\u029c\u029f\u0274\u0280\u028f\u0262\u01eb\u1d00-\u1d2b\ua730\ua731]')
_MEDIA_EXT_RE = re.compile(r'\.(mp4|mkv|avi|mov|flv|wmv|ts|m4v|webm)$', re.IGNORECASE)
_SE_COMBO_RE = re.compile(
    r'(?<![A-Za-z0-9])S(?:eason)?[\s\-_.]*0*(\d{1,2})[\s\-_.\]\)]*[\[\(]?\s*E(?:P|pisode)?[\s\-_.]*0*(\d{1,4})(?![A-Za-z0-9])',
    re.IGNORECASE)
_S_ONLY_RE = re.compile(r'(?<![A-Za-z0-9])S(?:eason)?[\s\-_.]*0*(\d{1,2})(?![A-Za-z0-9])', re.IGNORECASE)
_E_ONLY_RE = re.compile(r'(?<![A-Za-z0-9])E(?:P|pisode)?[\s\-_.]*0*(\d{1,4})(?![A-Za-z0-9])', re.IGNORECASE)
_JUNK_WORDS_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:x264|x265|h\.?26[45]|hevc|avc|10\s?bit|web-?dl|web-?rip|blu-?ray|bd-?rip|br-?rip|hd-?rip|dvd-?rip|'
    r'aac|ac3|eac3|ddp?5\.1|dual\s*audio|multi\s*audio|hindi|english|japanese|tamil|telugu|esub|e-?sub|sub(?:bed|s)?|dub(?:bed)?|'
    r'fan\s*dub|uncut|hd|fhd|uhd|hdri|hdrip|hdr10|hdr|repack|proper|remux)(?![A-Za-z0-9])', re.IGNORECASE)


def parse_release_name(name):
    """Return dict(title, season, episode, quality) — koi cheez na mile to None."""
    s = os.path.basename(name or '')
    s = _MEDIA_EXT_RE.sub('', s).replace('_', ' ')
    s = re.sub(r'\s+', ' ', s).strip()
    season = episode = None
    m = _SE_COMBO_RE.search(s)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        s = s[:m.start()] + ' ' + s[m.end():]
    else:
        m_e = _E_ONLY_RE.search(s)
        if m_e:
            episode = int(m_e.group(1))
            s = s[:m_e.start()] + ' ' + s[m_e.end():]
        m_s = _S_ONLY_RE.search(s)
        if m_s:
            season = int(m_s.group(1))
            s = s[:m_s.start()] + ' ' + s[m_s.end():]
    quality = None
    m_q = re.search(r'(?<![A-Za-z0-9])(2160|1440|1080|720|576|480|360|240)\s*p(?![A-Za-z0-9])', s, re.IGNORECASE)
    if m_q:
        quality = f'{m_q.group(1)}p'
    # bracket ke andar title ho sakta hai ("[Group] [S-01] [EP-09] [Show Name] [480p]") — pehle candidates yaad rakho
    _brs = [(m.start(), m.group(1).strip()) for m in re.finditer(r'\[([^\]]*)\]', s)]
    # brackets / round brackets (group, quality, audio tags) poore hata do
    s = re.sub(r'\[[^\]]*\]', ' ', s)
    s = re.sub(r'\([^)]*\)', ' ', s)
    s = re.sub(r'(?<![A-Za-z0-9])(?:2160|1440|1080|720|576|480|360|240)\s*p(?![A-Za-z0-9])', ' ', s, flags=re.IGNORECASE)
    s = _JUNK_WORDS_RE.sub(' ', s)
    # fancy-font (𝐀ɴɪᴍᴇ 𝐅ᴜʀʏ jaise) uploader/brand words hata do
    s = ' '.join(w for w in s.split() if not _FANCY_CH.search(w))
    title = re.sub(r'\s+', ' ', s).strip(' .-_|~:')
    title = re.sub(r'\s+in$', '', title, flags=re.IGNORECASE).strip(' .-_|~:')     # "Show S02E06 in Hindi" ka bacha "in"
    if not title:
        cands = []
        for pos, txt in _brs:
            t = _JUNK_WORDS_RE.sub(' ', txt)
            t = re.sub(r'(?<![A-Za-z0-9])(?:2160|1440|1080|720|576|480|360|240)\s*p(?![A-Za-z0-9])', ' ', t, flags=re.IGNORECASE)
            t = re.sub(r'\s+', ' ', t).strip(' .-_')
            if (not t or len(t) < 3 or _FANCY_CH.search(t) or pos == 0 or '@' in t or re.search(r'\.[a-z]{2,4}\b', t, re.I)
                    or _SE_COMBO_RE.fullmatch(t) or _S_ONLY_RE.fullmatch(t) or _E_ONLY_RE.fullmatch(t)
                    or re.fullmatch(r'[\d\s.\-_]+', t)):
                continue
            cands.append(t)
        if cands:
            title = max(cands, key=len)
    if episode is None:
        # bina E/EP ke "Title - 09" jaisa naam
        m_n = re.search(r'(?:^|[\s\-_])0*(\d{1,3})\s*$', title)
        if m_n and title[:m_n.start()].strip(' .-_'):
            episode = int(m_n.group(1))
            title = title[:m_n.start()].strip(' .-_')
    return {'title': title or None, 'season': season, 'episode': episode, 'quality': quality}


def build_fandub_caption(src_name, out_path, lang_name='Hindi', channel='@SBANIME', blacklist=None):
    """Fan-dub output ka caption (extension ke bina):
         Magical Explorer S01E09 480p x264 (Hindi Fan Dub) ESub [@SBANIME]
    x264/x265 + quality + ESub — output file ke asli streams se (ffprobe)."""
    info = parse_release_name(src_name)
    title, season, episode = info['title'], info['season'], info['episode']
    if not title:                                   # parse fail — purana parser
        try:
            t2, s2, e2 = extract_anime_info(os.path.basename(src_name), {}, blacklist=blacklist)
        except Exception:
            t2, s2, e2 = None, None, None
        title = (t2 or '').strip() or _MEDIA_EXT_RE.sub('', os.path.basename(src_name))
        season = season or s2
        episode = episode or e2
    md = get_media_metadata(out_path)
    quality = detect_quality_from_metadata(md) or info['quality']
    if not quality:
        for st in md.get('streams', []):
            if st.get('codec_type') == 'video' and st.get('height'):
                quality = f"{st['height']}p"
                break
    codec = None
    esub = False
    for st in md.get('streams', []):
        ct = st.get('codec_type')
        if ct == 'video' and not codec:
            cn = (st.get('codec_name') or '').lower()
            codec = {'h264': 'x264', 'hevc': 'x265', 'av1': 'AV1', 'vp9': 'VP9'}.get(cn, cn.upper() or None)
        elif ct == 'subtitle':
            lg = ((st.get('tags') or {}).get('language') or 'und').lower()
            if lg in ('eng', 'en', 'und', ''):
                esub = True
    parts = [title]
    if episode is not None:
        parts.append(f"S{(season or 1):02d}E{episode:02d}" if episode < 100 else f"S{(season or 1):02d}E{episode}")
    if quality:
        parts.append(quality)
    if codec:
        parts.append(codec)
    parts.append(f"({lang_name or 'Hindi'} Fan Dub)")
    if esub:
        parts.append('ESub')
    if channel:
        parts.append(f'[{channel}]')
    return re.sub(r'\s+', ' ', ' '.join(parts)).strip()
