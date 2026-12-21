#!/usr/bin/env python3
"""
GH Ribbon feed harvester.

Draait in GitHub Actions, niet in de browser. Haalt alle feeds server-side op
en schrijft data/feeds.json weg. De pagina laadt alleen dat bestand, van
dezelfde origin -- geen CORS, geen proxy, geen rate limits.

Ontwerpkeuzes die ertoe doen:
  * Een falende feed laat de rest ongemoeid en gooit oude items niet weg.
  * Items van een vorige run blijven staan (tot MAX_AGE_DAYS), zodat een
    tijdelijk kapotte bron geen gat in de ribbon slaat.
  * Per feed wordt de status meegeschreven, zodat de pagina kan tonen wat
    er misging in plaats van stil leeg te blijven.
"""

import csv
import json
import pathlib
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import unescape

import difflib
import gzip
import feedparser

OUT           = pathlib.Path("data/feeds.json")
ARCHIVE_DIR   = pathlib.Path("data/archive")      # één CSV per maand (YYYY-MM.csv), opent in Excel/Numbers
ARCHIVE_INDEX = ARCHIVE_DIR / "index.json"        # lijst van maanden; de pagina laadt alleen wat nodig is
ARCHIVE_COLS  = ["seen_date", "published", "category", "source", "feed", "title", "url"]
MAX_AGE_DAYS  = 21     # ouder dan dit valt uit de cache
# Trage onderwerpen: hier verschijnt minder nieuws, dus items mogen langer blijven.
MAX_AGE_PER_CAT = {"pandemic": 60, "ntd": 45, "amr": 30, "srhr": 45, "eu": 30}
# AMR en NTDs vulden bijna de helft van de cache (21-11-2026: 304 van 700). Per
# bron bewaren we hoogstens zoveel items, de nieuwste.
MAX_IN_CACHE_PER_FEED = 30
MAX_PER_FEED  = 12     # per bron meenemen
MAX_TOTAL     = 700    # harde bovengrens op het bestand
TIMEOUT       = 25
RETRIES       = 2

# Een echte browser-User-Agent. Dit is de reden dat dit server-side wél lukt:
# Cloudflare weigert de generieke UA's van gratis CORS-proxies.
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# ---------------------------------------------------------------------------
# Feeds. cat moet overeenkomen met de filterknoppen in index.html:
#   who | promed | emerg | global | amr | ntd | pandemic | srhr | eu | journal | policy | news
# Een feed die blijft falen kun je gewoon uitcommentariëren.
# ---------------------------------------------------------------------------
def gnews(zoekterm: str) -> str:
    """Google News RSS als vangnet. Werkt waar Cloudflare de directe feed
    blokkeert (Politico, Euractiv, Eurosurveillance) of waar een site
    helemaal geen RSS meer aanbiedt. Levert kop + link, geen samenvatting."""
    return ("https://news.google.com/rss/search?q=" +
            urllib.parse.quote(zoekterm) + "&hl=en-GB&gl=GB&ceid=GB:en")


# ---------------------------------------------------------------------------
# Bronnen. Elke bron heeft een lijst kandidaat-URL's: de eerste die werkt
# wint. De laatste is meestal een Google News-zoekopdracht, zodat een bron
# nooit helemaal stilvalt. In de Actions-log zie je welke kandidaat het werd.
# ---------------------------------------------------------------------------
# Tags waarop we de algemene feeds van Politico en Euractiv filteren (deel van het woord volstaat).
GEZONDHEIDSTAGS = ["health", "pharma", "medicin", "vaccin", "pandemic", "antimicrobial", "disease",
                   "cancer", "hera", "ema ", "drug", "hospital", "epidemic", "outbreak", "mpox", "ebola"]

FEEDS = [
    # --- WHO ----------------------------------------------------------------
    # De RSS van WHO-nieuws serveert sinds een tijd stukken uit 2020 (die vallen
    # weg op leeftijd); de API die who.int zelf gebruikt is wel actueel.
    {"label": "WHO News", "cat": "who", "urls": [
        {"api": "who", "basis": "https://www.who.int/news/item",
         "url": "https://www.who.int/api/news/newsitems?sf_culture=en&$orderby=PublicationDateAndTime%20desc&$top=12"},
        "https://www.who.int/rss-feeds/news-english.xml"]},
    {"label": "WHO Disease Outbreak News", "cat": "who", "urls": [
        # De DON-RSS geeft 404 (gemeten 10-11-2026); de API werkt.
        {"api": "who", "basis": "https://www.who.int/emergencies/disease-outbreak-news/item",
         "url": "https://www.who.int/api/news/diseaseoutbreaknews?sf_culture=en&$orderby=PublicationDateAndTime%20desc"
                "&$top=12&$select=Title,OverrideTitle,UseOverrideTitle,ItemDefaultUrl,UrlName,PublicationDateAndTime,Summary"},
        "https://www.who.int/rss-feeds/disease-outbreak-news-english.xml",
        gnews("site:who.int disease outbreak news")]},
    {"label": "WHO Alert", "cat": "who", "urls": [
        "https://www.google.com/alerts/feeds/07358569115421849873/153340034560442073"]},
    {"label": "UN News Health", "cat": "who", "urls": [
        "https://news.un.org/feed/subscribe/en/news/topic/health/feed/rss.xml",
        gnews("site:news.un.org health")]},
    # WHO-regio's: Geneve domineerde; nu ook de Amerika's, Afrika en Europa.
    {"label": "PAHO", "cat": "who", "urls": [
        "https://www.paho.org/en/rss.xml",
        gnews("site:paho.org")]},
    {"label": "WHO Africa", "cat": "who", "urls": [
        "https://www.afro.who.int/rss/featured-news.xml",
        gnews("site:afro.who.int")]},
    {"label": "WHO Europe", "cat": "who", "urls": [
        gnews("site:who.int/europe")]},

    # --- Outbreak / surveillance --------------------------------------------
    # ProMED: geen feed meer sinds de nieuwe (betaalde) site; /feed/ geeft 404
    # (gemeten 10-11-2026). De Google News-zoekopdracht "ProMED-mail outbreak"
    # leverde stukken óver ProMED van willekeurige sites. Daarom uit.
    {"label": "CIDRAP Public Health", "cat": "promed", "urls": [
        "https://www.cidrap.umn.edu/news/91/rss",
        # sinds ~14-12-2026 weigert cidrap.umn.edu deze feed (403); dan via Google News
        gnews("site:cidrap.umn.edu when:7d")]},
    {"label": "CIDRAP Pandemic Influenza", "cat": "promed", "urls": [
        "https://www.cidrap.umn.edu/news/86/rss",
        gnews("site:cidrap.umn.edu (intitle:flu OR intitle:influenza OR intitle:H5N1) when:14d")]},
    {"label": "Eurosurveillance", "cat": "promed", "urls": [
        # eurosurveillance.org zit achter een Cloudflare-uitdaging; Crossref heeft
        # elk nieuw artikel binnen een dag (ISSN 1560-7917).
        {"api": "crossref", "basis": "https://www.eurosurveillance.org/content/",
         "url": "https://api.crossref.org/journals/1560-7917/works?sort=published&order=desc&rows=12"
                "&select=DOI,title,published,issued,abstract"},
        gnews("site:eurosurveillance.org")]},
    # One Health / H5N1: dierziekten komen eerst bij WOAH binnen.
    {"label": "WOAH", "cat": "promed", "urls": [
        "https://www.woah.org/en/feed/",
        gnews("site:woah.org")]},
    # BEACON (Boston University, open opvolger van ProMED) geprobeerd 21-11-2026:
    # de site geeft 403 aan datacenter-IP's en Google News kent alleen de
    # startpagina. Daarom (nog) niet.

    # --- Health emergencies ---------------------------------------------------
    {"label": "Health Emergency", "cat": "emerg", "urls": [
        "https://www.google.com/alerts/feeds/07358569115421849873/3291854287981540699"]},
    {"label": "ReliefWeb Health", "cat": "emerg", "urls": [
        # De RSS geeft een lege 202 (botuitdaging); de API v2 wil een goedgekeurde
        # appname, als secret RELIEFWEB_APPNAME. Tot die er is: Google News.
        {"api": "reliefweb",
         "url": "https://api.reliefweb.int/v2/reports?appname={appname}&preset=latest&limit=12"
                "&filter[field]=theme.name&filter[value]=Health"
                "&fields[include][]=url_alias&fields[include][]=date.original&fields[include][]=source.shortname"},
        gnews("site:reliefweb.int health emergency")]},
    # Gezondheidszorg in conflict (Gaza, Sudan, Oekraïne), aanvallen op zorg.
    {"label": "MSF", "cat": "emerg", "urls": [
        "https://www.msf.org/rss/all",
        gnews("site:msf.org")]},

    # --- Global health ----------------------------------------------------------
    {"label": "Global Health", "cat": "global", "urls": [
        "https://www.google.com/alerts/feeds/07358569115421849873/5068632798327940500"]},
    # ECDC: officiele taxonomie-feeds (zie https://www.ecdc.europa.eu/en/rss-feeds).
    # De oude adressen /en/news-events/rss en /en/rss bestaan niet; daardoor viel deze bron
    # terug op Google News. Er is geen feed voor de pagina "Public health events".
    {"label": "ECDC", "cat": "global", "urls": [
        "https://www.ecdc.europa.eu/en/taxonomy/term/1307/feed",       # nieuws en persberichten
        gnews("site:ecdc.europa.eu")]},
    {"label": "ECDC Epidemiological updates", "cat": "emerg", "urls": [
        "https://www.ecdc.europa.eu/en/taxonomy/term/1310/feed",
        gnews("site:ecdc.europa.eu epidemiological update")]},
    # Het wekelijkse Communicable Disease Threats Report is gestopt na week 42
    # (16-10-2026). ECDC publiceert nu dagelijks op deze pagina; die heeft geen RSS.
    {"label": "ECDC Public health events", "cat": "emerg", "urls": [
        {"api": "ecdc_events", "url": "https://www.ecdc.europa.eu/en/public-health-events"
                                      "?f%5B0%5D=status%3Aactive&sort_bef_combine=publication_date_DESC&items_per_page=25",
         "basis": "https://www.ecdc.europa.eu"}]},
    {"label": "ECDC Risk assessments", "cat": "emerg", "urls": [
        "https://www.ecdc.europa.eu/en/taxonomy/term/1295/feed",
        gnews("site:ecdc.europa.eu risk assessment")]},
    {"label": "Africa CDC", "cat": "global", "urls": [
        "https://africacdc.org/news-item/feed/",       # /news/feed/ en /feed/ zijn leeg
        gnews("site:africacdc.org")]},
    {"label": "Think Global Health", "cat": "global", "urls": [
        # Geen RSS meer (alle feed-adressen 404, gemeten 10-11-2026).
        gnews("site:thinkglobalhealth.org")]},
    # De grote financiers. Gavi, Global Fund en CEPI hebben geen werkende RSS
    # (404, gemeten 21-11-2026).
    {"label": "Gavi / Global Fund / CEPI", "cat": "global", "urls": [
        gnews('Gavi OR "Global Fund" OR CEPI OR Unitaid replenishment OR funding OR pledge')]},
    {"label": "UNAIDS", "cat": "global", "urls": [
        "https://www.unaids.org/en/rss.xml",
        gnews("site:unaids.org")]},
    {"label": "Lancet Countdown", "cat": "global", "urls": [
        "https://www.lancetcountdown.org/feed/",
        gnews('"Lancet Countdown" climate health')]},
    {"label": "WHO financing & reform", "cat": "global", "urls": [
        gnews('WHO withdrawal OR "WHO budget" OR "WHO reform" OR "Lusaka Agenda" OR "investment round" "World Health Organization"')]},
    {"label": "Local manufacturing", "cat": "global", "urls": [
        gnews('"vaccine manufacturing" Africa OR "local manufacturing" medicines OR "mRNA hub" OR "regional manufacturing" vaccines')]},

    # --- SRHR ---------------------------------------------------------------------
    # Nederlandse prioriteit; stond nergens in de ribbon.
    {"label": "UNFPA", "cat": "srhr", "urls": [
        "https://www.unfpa.org/rss.xml",              # geen datums: eerste keer gezien telt
        gnews("site:unfpa.org")]},
    {"label": "Guttmacher", "cat": "srhr", "urls": [
        "https://www.guttmacher.org/rss.xml",
        gnews("site:guttmacher.org")]},
    {"label": "SRHR news", "cat": "srhr", "urls": [
        gnews('"sexual and reproductive health" OR SRHR OR "global gag rule" OR "Mexico City policy" OR "family planning" funding OR "maternal mortality"')]},

    # --- EU & NL ------------------------------------------------------------------
    {"label": "EU health policy", "cat": "eu", "alleen_gezondheid": True, "urls": [
        gnews('"European Commission" health OR HERA OR EU4Health OR "Global Health Resilience Initiative" OR "Team Europe" health OR "EU global health"')]},
    {"label": "Council of the EU (health)", "cat": "eu", "alleen_gezondheid": True, "urls": [
        # De persfeed van consilium.europa.eu heeft geen datums en geen tags.
        gnews("site:consilium.europa.eu health")]},
    {"label": "Rijksoverheid VWS", "cat": "eu", "urls": [
        # feeds.rijksoverheid.nl bestaat niet meer; dit is de 'RSS-link' van de
        # nieuwspagina, gefilterd op nieuwsberichten van VWS.
        "https://www.rijksoverheid.nl/api/rss?query=" + urllib.parse.quote(json.dumps({
            "filters": [{"field": "content_type", "values": ["pro:newsDocument"], "type": "all"},
                        {"field": "ministry", "values": ["Ministerie van Volksgezondheid, Welzijn en Sport"], "type": "all"}],
            "resultSearchTerm": "", "pageTitle": "Nieuws"}, separators=(",", ":"))),
        gnews("site:rijksoverheid.nl volksgezondheid")],
     "alleen_gezondheid": True},
    {"label": "RIVM", "cat": "eu", "urls": [
        "https://www.rivm.nl/nieuws/rss.xml",
        gnews("site:rivm.nl")]},

    # --- AMR ----------------------------------------------------------------------
    {"label": "CIDRAP Stewardship", "cat": "amr", "urls": [
        "https://www.cidrap.umn.edu/news/48/rss",
        gnews("site:cidrap.umn.edu (intitle:antibiotic OR intitle:antimicrobial OR intitle:resistant OR intitle:resistance) when:14d")]},
    {"label": "AMR Industry / news", "cat": "amr", "urls": [
        "https://www.news-medical.net/tag/feed/Antimicrobial-Resistance.aspx",
        gnews("antimicrobial resistance policy")]},

    # --- Journals --------------------------------------------------------------------
    {"label": "AMR policy & research", "cat": "amr", "urls": [
        gnews('"antimicrobial resistance" OR "drug-resistant" OR superbugs')]},
    {"label": "AMR global governance", "cat": "amr", "urls": [
        gnews('Quadripartite AMR OR "Global Leaders Group" antimicrobial OR "Independent Panel on Evidence" antimicrobial')]},
    {"label": "Antibiotic R&D (GARDP, CARB-X)", "cat": "amr", "urls": [
        gnews('GARDP OR CARB-X OR "AMR Action Fund" antibiotic')]},
    {"label": "ReAct", "cat": "amr", "urls": [
        # De RSS en de WordPress-API zijn leeg (gemeten 10-11-2026).
        gnews("site:reactgroup.org")]},

    # --- Neglected tropical diseases ------------------------------------------
    {"label": "PLOS NTDs", "cat": "ntd", "urls": [
        "https://journals.plos.org/plosntds/feed/atom"]},
    {"label": "NTD news", "cat": "ntd", "urls": [
        gnews('"neglected tropical diseases" OR schistosomiasis OR trachoma OR onchocerciasis OR leishmaniasis OR "sleeping sickness" OR "lymphatic filariasis"')]},
    {"label": "WHO NTDs", "cat": "ntd", "urls": [
        gnews('WHO "neglected tropical disease" eliminated OR elimination')]},
    {"label": "DNDi", "cat": "ntd", "urls": [
        {"api": "wp", "timeout": 60, "url": "https://dndi.org/wp-json/wp/v2/news?per_page=12&_fields=title,link,excerpt,date_gmt"},   # /feed/ is leeg
        gnews("site:dndi.org")]},
    {"label": "Uniting to Combat NTDs", "cat": "ntd", "urls": [
        # Alles achter een 403 voor datacenter-IP's (gemeten 10-11-2026).
        gnews("site:unitingtocombatntds.org")]},

    # --- Pandemic agreement, PABS, IHR -----------------------------------------
    {"label": "Pandemic Agreement", "cat": "pandemic", "urls": [
        gnews('"pandemic agreement" WHO')]},
    {"label": "PABS / IGWG", "cat": "pandemic", "urls": [
        gnews('PABS pathogen access benefit sharing OR IGWG pandemic')]},
    {"label": "IHR amendments", "cat": "pandemic", "urls": [
        gnews('"International Health Regulations" amendments OR "pandemic emergency"')]},
    {"label": "Pandemic Fund & financing", "cat": "pandemic", "urls": [
        gnews('"Pandemic Fund" OR "pandemic preparedness" financing WHO')]},

    {"label": "The Lancet", "cat": "journal", "urls": [
        "https://www.thelancet.com/rssfeed/lancet_online.xml"]},
    {"label": "Lancet Global Health", "cat": "journal", "urls": [
        "https://www.thelancet.com/rssfeed/langlo_online.xml"]},
    {"label": "BMJ", "cat": "journal", "urls": [
        "https://feeds.bmj.com/bmj/recent",
        "https://www.bmj.com/rss/recent.xml",
        gnews("site:bmj.com research")]},
    {"label": "BMJ Global Health", "cat": "journal", "urls": [
        "https://gh.bmj.com/rss/current.xml",
        "https://feeds.bmj.com/bmjgh/recent",
        gnews("site:gh.bmj.com")]},
    {"label": "PLOS Global Public Health", "cat": "journal", "urls": [
        "https://journals.plos.org/globalpublichealth/feed/atom"]},

    # --- Policy -----------------------------------------------------------------------------
    {"label": "Health Policy Watch", "cat": "policy", "urls": [
        "https://healthpolicy-watch.news/feed/"]},
    # VS-financiering (PEPFAR, USAID, begrotingen): de beste tracker.
    {"label": "KFF Global Health Policy", "cat": "policy", "urls": [
        "https://www.kff.org/global-health-policy/feed/",
        gnews("site:kff.org global health")]},
    {"label": "Geneva Health Files", "cat": "policy", "urls": [
        # Sinds maart 2026 op Ghost (newsletter.genevahealthfiles.com); Substack blokkeert.
        "https://newsletter.genevahealthfiles.com/rss/",
        gnews("site:genevahealthfiles.com")]},
    {"label": "Politico EU Health", "cat": "policy", "urls": [
        # De sectiefeed geeft HTML, ?cat=96 een Cloudflare-uitdaging. De hoofdfeed
        # werkt; daaruit alleen de gezondheidsstukken.
        {"url": "https://www.politico.eu/feed/", "tags": GEZONDHEIDSTAGS},
        gnews("site:politico.eu health")]},
    # Euractiv heet sinds eind september 2026 Rapporteur (rapporteur.com); de oude
    # hoofdfeed op euractiv.com levert die stukken. Sectiefeeds: Cloudflare-uitdaging.
    {"label": "Rapporteur (ex-Euractiv)", "cat": "policy", "urls": [
        {"url": "https://www.euractiv.com/feed/", "tags": GEZONDHEIDSTAGS},
        gnews("site:euractiv.com health")]},

    # --- News ------------------------------------------------------------------------------------
    {"label": "STAT News", "cat": "news", "urls": [
        "https://www.statnews.com/feed/"]},
    {"label": "Devex Global Health", "cat": "news", "urls": [
        "https://www.devex.com/news/feed.rss",          # /news/feed zit achter een captcha
        gnews("site:devex.com global health")]},
    # Partnerland Zuid-Afrika: hiv, tb, financiering.
    {"label": "Bhekisisa", "cat": "news", "urls": [
        "https://bhekisisa.org/feed/",
        gnews("site:bhekisisa.org")]},
    # Gates Foundation Grand Challenges: geen eigen RSS, dus via Google News
    {"label": "Grand Challenges", "cat": "news", "urls": [
        gnews("site:grandchallenges.org"),
        gnews('"Grand Challenges" Gates Foundation')]},
]


# ---------------------------------------------------------------------------
# Relevantiescore. Bepaalt welke 30 items de pagina laat zien.
# Twee componenten: hoe global-health-gericht is de bron, en hoeveel
# relevante termen staan er in titel (dubbel gewicht) en samenvatting.
# Trefwoorden aanpassen aan je portefeuille is de makkelijkste manier om
# de ribbon scherper te krijgen -- pas gerust deze twee tabellen aan.
# ---------------------------------------------------------------------------
BRONGEWICHT = {
    "Health Policy Watch": 4, "Geneva Health Files": 4, "WHO News": 4,
    "WHO Disease Outbreak News": 4, "Lancet Global Health": 4,
    "Think Global Health": 4, "BMJ Global Health": 3, "WHO Alert": 3,
    "PLOS Global Public Health": 3, "Africa CDC": 3, "UN News Health": 3,
    "Global Health": 3, "Health Emergency": 3, "ReliefWeb Health": 2,
    "Devex Global Health": 2, "ECDC": 3, "ECDC Epidemiological updates": 3, "ECDC Public health events": 3,
    "ECDC Risk assessments": 3, "Eurosurveillance": 2,
    "Politico EU Health": 2, "Rapporteur (ex-Euractiv)": 2, "CIDRAP Public Health": 2,
    "CIDRAP Pandemic Influenza": 3,
    "CIDRAP Stewardship": 2, "ProMED": 2, "AMR Industry / news": 2,
    "The Lancet": 1, "BMJ": 1, "STAT News": 1,
    "Grand Challenges": 2,
    "AMR policy & research": 2, "AMR global governance": 3, "Antibiotic R&D (GARDP, CARB-X)": 2, "ReAct": 3,
    "PLOS NTDs": 2, "NTD news": 2, "WHO NTDs": 3, "DNDi": 3, "Uniting to Combat NTDs": 3,
    "Pandemic Agreement": 4, "PABS / IGWG": 4, "IHR amendments": 3, "Pandemic Fund & financing": 3,
    "PAHO": 3, "WHO Africa": 3, "WHO Europe": 3, "WOAH": 3, "MSF": 2,
    "Gavi / Global Fund / CEPI": 3, "UNAIDS": 3, "Lancet Countdown": 3, "WHO financing & reform": 3,
    "Local manufacturing": 2, "UNFPA": 3, "Guttmacher": 2, "SRHR news": 2,
    "EU health policy": 3, "Council of the EU (health)": 3, "Rijksoverheid VWS": 1, "RIVM": 2,
    "KFF Global Health Policy": 3, "Bhekisisa": 2,
}

# Trefwoorden en hun gewicht. Matching op hele woorden (meervoud-s mag), dus
# "who" telt niet meer in "who got it?". Woorden met hoofdletters (WHO, AMR, UN,
# PABS) tellen alleen in die schrijfwijze: dan is het de organisatie of de
# afkorting, niet het Engelse woordje. Titel telt dubbel, samenvatting enkel.
TERMEN = {
    # kern van de portefeuille
    5: ["pandemic agreement", "pandemic treaty", "PABS", "IGWG", "pandemisch",
        "international health regulations", "IHR", "World Health Assembly", "WHA", "Executive Board",
        "global health architecture", "pandemic fund", "pathogen access", "benefit sharing",
        "neglected tropical", "NTD", "NTDs", "antimicrobial resistance", "AMR",
        # paraatheidsbeoordelingen (JEE, SPAR, PHEPA, IHR benchmarks): eigen tools in de toolbox
        "preparedness assessment", "PHEPA", "joint external evaluation", "JEE", "SPAR",
        "states parties self-assessment", "IHR benchmark", "preparedness and response",
        # EU-mondiale gezondheid en de WHO-architectuur
        "Global Health Resilience Initiative", "GHRI", "EU Global Health Strategy", "Lusaka Agenda",
        "withdrawal from WHO", "withdraw from WHO", "withdrawal from the World Health Organization",
        "mondiale gezondheid", "wereldgezondheid"],
    3: ["WHO", "world health organization", "Tedros", "director-general",
        "pandemic preparedness", "health security", "health emergency", "outbreak",
        "one health", "universal health coverage", "UHC", "health financing", "global health",
        "global fund", "gavi", "CEPI", "unitaid", "UNAIDS", "africa cdc", "ECDC", "HERA",
        "WTO", "TRIPS", "health equity", "low- and middle-income", "LMIC", "LMICs",
        "development aid", "official development assistance", "aid cuts", "funding cuts",
        "PEPFAR", "USAID", "State Department", "donor", "donors", "replenishment",
        "EU health", "health ministers", "EPSCO", "European Commission", "Council of the EU",
        "G20", "G7", "UN General Assembly", "UNGA", "COP31", "heat-health",
        # SRHR en vrouwengezondheid
        "SRHR", "sexual and reproductive health", "reproductive health", "reproductive rights",
        "family planning", "contraception", "contraceptive", "abortion", "maternal mortality",
        "global gag rule", "Mexico City policy", "Mexico City Policy", "women's health", "gender equality",
        "UNFPA", "female genital mutilation", "FGM",
        # EU
        "Team Europe", "Global Gateway", "DG SANTE", "EU4Health", "European Health Union",
        # WHO-crisis en financiering
        "WHO budget", "WHO reform", "WHO restructuring", "investment round", "assessed contributions",
        "WHO withdrawal", "leaves WHO", "quits WHO",
        # productie, toegang, conflict
        "local manufacturing", "vaccine manufacturing", "regional manufacturing", "mRNA hub",
        "technology transfer", "attacks on health care", "attacks on healthcare", "health workers killed",
        "WOAH", "Lancet Countdown", "lenacapavir", "cancer vaccine", "malaria vaccine", "TB vaccine",
        "tuberculosis vaccine", "new antibiotic", "antibioticaresistentie"],
    # klimaat telt pas echt in combinatie met gezondheid
    4: ["climate and health", "climate-health", "health and climate", "Health Day"],
    2: ["vaccine", "vaccination", "epidemic", "surveillance", "cholera", "mpox", "measles", "polio",
        "ebola", "marburg", "influenza", "bird flu", "H5N1", "tuberculosis", "malaria", "HIV",
        "dengue", "yellow fever", "antibiotic", "antibiotics", "superbug", "drug-resistant", "stewardship",
        "schistosomiasis", "trachoma", "onchocerciasis", "river blindness", "leishmaniasis",
        "sleeping sickness", "lymphatic filariasis", "chagas", "snakebite", "leprosy", "yaws",
        "elimination", "eliminate", "eliminated", "humanitarian", "refugees", "health workforce",
        "essential medicines", "substandard", "falsified", "medical countermeasures",
        "climate", "pandemic", "zoonotic", "funding", "funds", "aid", "financing", "civil society",
        "immunization", "immunisation", "malnutrition", "air pollution", "air quality", "tobacco",
        "guidelines", "guidance", "maternal", "child health", "2030 Agenda", "SDG", "SDGs",
        "noncommunicable", "non-communicable", "NCD", "NCDs", "mental health", "digital health",
        "artificial intelligence", "AI", "misinformation", "disinformation", "infodemic",
        "vaccine hesitancy", "anti-vaccine", "HIV prevention", "PrEP", "breakthrough", "first-ever",
        "world first", "landmark", "One Health", "avian influenza", "Gaza", "Sudan", "conflict"],
    # internationale reikwijdte: daar gaat het om
    1: ["international", "worldwide", "cross-border", "multilateral", "countries", "regional",
        "United Nations", "UN", "African Union", "member states", "global", "ministers", "summit"],
    # ruis: beroemdheden, entertainment, sport en lokale incidenten zonder internationale impact
    -8: ["singer", "actress", "actor", "rapper", "celebrity", "pop star", "rock star", "tour dates",
         "concert", "cancels shows", "postpone shows", "hospitalized", "hospitalised", "rushed to hospital",
         "plane incident", "arrested", "arrest", "page six", "tmz", "royal family", "footballer",
         "nfl", "nba", "premier league", "jet lag", "horoscope", "recipe",
         # ruis: studiegidsen, vacatures en archiefstukken ("On this day") zonder nieuwswaarde
         "unit of study", "course outline", "course code", "syllabus", "postgraduate", "undergraduate",
         "master of", "tuition", "scholarship", "fellowship", "job opening", "internship", "consultant",
         "on this day", "from the archives", "scmp archive", "years ago today",
         # lokale meldingen zonder internationale impact
         "possible measles exposure", "measles exposure reported", "measles exposure at"],
    # ruis: onderzoeksverslagen (klinisch, technisch). Beleidsstukken in tijdschriften
    # ([Health Policy], [Comment] over WHO) halen het via de kern-termen alsnog.
    -4: ["case report", "a case of", "systematic review", "meta-analysis", "cohort", "randomised",
         "randomized", "immunogenicity", "efficacy and safety", "cross-sectional", "retrospective",
         "prevalence of", "in vitro", "mouse model", "mice", "peptide", "pharmacogenomics",
         "scoping review", "gene therapy", "lipid", "blood-pressure", "stroke", "oncology"],
    # ruis: klinisch/commercieel VS-nieuws dat hier zelden toe doet
    -3: ["earnings", "IPO", "stock", "shares", "acquisition", "medicare",
         "medicaid", "obesity drug", "series a", "series b", "funding round", "STAT+",
         "FDA approves", "biotech", "chatbot", "chatbots"],
}

# Uitgevers-tier, op domein (achtervoegsel: "who.int" dekt ook "afro.who.int").
# Omhoog: officiële instanties en gespecialiseerde (beleids)media. Omlaag:
# persbureau-doorplaatsingen, contentfabrieken en voorspelbare onderzoeksruis.
UITGEVER_TIER = {
    4: ["who.int", "news.un.org", "un.org", "ecdc.europa.eu", "africacdc.org", "paho.org",
        "unaids.org", "theglobalfund.org", "gavi.org", "cepi.net", "unitaid.org", "woah.org",
        "fao.org", "unicef.org", "worldbank.org", "wto.org", "consilium.europa.eu", "ec.europa.eu",
        "europa.eu", "rivm.nl", "rijksoverheid.nl", "government.nl"],
    3: ["healthpolicy-watch.news", "genevahealthfiles.com", "devex.com", "thinkglobalhealth.org",
        "cidrap.umn.edu", "reliefweb.int", "msf.org", "doctorswithoutborders.org", "ifrc.org",
        "cgdev.org", "kff.org", "politico.eu", "rapporteur.com", "euractiv.com"],
    2: ["thelancet.com", "bmj.com", "nature.com", "science.org", "nejm.org", "eurosurveillance.org",
        "reuters.com", "apnews.com", "theguardian.com", "ft.com", "nytimes.com", "economist.com",
        "bbc.com", "bbc.co.uk", "aljazeera.com", "dw.com", "france24.com", "lemonde.fr", "nos.nl",
        "nrc.nl", "thehindu.com", "nation.africa", "dailymaverick.co.za", "thejakartapost.com",
        "scmp.com", "cdc.gov", "nih.gov", "gov.uk", "ukhsa.gov.uk", "passblue.com", "theconversation.com"],
    -3: ["news-medical.net", "medicalxpress.com", "eurekalert.org", "sciencedaily.com",
         "healthcareitnews.com", "fiercehealthcare.com", "beckershospitalreview.com", "borgenproject.org",
         "msn.com", "yahoo.com", "newsbreak.com", "medscape.com"],
    -6: ["businesswire.com", "prnewswire.com", "globenewswire.com", "einpresswire.com", "accesswire.com",
         "newswire.com", "openpr.com", "prweb.com", "markets.businessinsider.com", "morningstar.com",
         "marketscreener.com", "finance.yahoo.com", "bioengineer.org", "scienmag.com", "miragenews.com",
         "oncodaily.com", "openaccessgovernment.org", "scirp.org", "cureus.com", "foodagribusiness.world",
         "asiaresearchnews.com"],
}

# Zoekopdrachten van de Google Alerts (die zie je niet in de feed-URL). Een bron
# krijgt geen punten voor de termen waarop hij zelf zoekt: dat 'global health' in
# de Global Health-alert staat, zegt niets over relevantie.
ALERT_ZOEKTERMEN = {
    "WHO Alert": ["WHO", "World Health Organization"],
    "Global Health": ["global health"],
    "Health Emergency": ["health emergency", "emergency"],
}

# Een ribbon over gezondheid: een stuk zonder één gezondheidswoord in kop of
# samenvatting (een algemeen COP31-verhaal, een verkiezing) krijgt geen
# inhoudspunten, hoe vaak "climate" of "summit" er ook in staat.
GEZONDHEID_RE = re.compile(
    r"health|disease|medic|vaccin|immuni[sz]|pandemic|epidemic|outbreak|virus|viral|infect|pathogen|"
    r"hospital|patient|clinic|drug|antibiot|antimicrob|superbug|malaria|tubercul|\bTB\b|\bHIV\b|aids\b|"
    r"ebola|cholera|polio|measles|mpox|dengue|marburg|influenza|\bflu\b|h5n1|\bNTDs?\b|leprosy|"
    r"leishmania|trachoma|schistosom|nutrition|malnutrition|mortality|surveillance|\bWHO\b|\bAMR\b|"
    r"\bUHC\b|\bPABS\b|\bIHR\b|gavi|global fund|unaids|cepi|africa cdc|ecdc|nurses?|doctors?|"
    r"reproductive|contracept|abortion|maternal|srhr|unfpa|\bmental|cancer|gezondheid|zorg|rivm", re.I)

PARTNERS_BESTAND = pathlib.Path("partners.json")
PARTNER_BONUS = 2      # nieuws over een partnerland, mits het ook inhoudelijk ergens over gaat
PARTNER_MIN_INHOUD = 5   # anders tilt elk binnenlands VS-verhaal mee


MIN_INHOUD_OPEN_WEB = 4   # minstens een kernwoord (gewicht 3) of twee lichtere

# Vacatures en persoonsprofielen (bio's, staff-pagina's) zijn geen nieuws. Ze zakken
# PROFIEL_STRAF punten, behalve een bio met nieuwswaarde: een benoeming, verkiezing of
# vertrek (bijv. de nieuwe DG van de WHO).
PROFIEL_STRAF = 20
PROFIEL_PAD = re.compile(r"/(people|person|profiles?|staff|faculty|our-team|team|members?|experts?|"
                         r"directory|bios?|biography|speakers?)/", re.I)
VACATURE_PAD = re.compile(r"/(jobs?|careers?|vacanc(?:y|ies)|vacatures?|recruitment|job-?openings?)(?:/|$|[?#])", re.I)
BIO_TITEL = re.compile(r"^(?:Dr\.? |Prof\.? )?[A-Z][a-z][\w.'’-]*(?: [A-Z][\w.'’-]*){1,4},\s*"
                       r"(?:MD|PhD|MPH|MSc|MS|DrPH|MBBS|FRCP|RN|PharmD|DVM)\b")
VACATURE_WOORDEN = ["vacature", "we are hiring", "we're hiring", "job description",
                    "apply now", "call for applications", "position available", "job posting",
                    "career opportunity", "postdoctoral position", "phd position", "major gifts"]
BIO_WOORDEN = ["curriculum vitae", "biography", "faculty profile", "staff profile", "meet our", "about the author"]
NIEUWS_OVER_PERSOON = ["director-general", "director general", "appointed", "appoints", "elected", "elects",
                       "nominated", "nominee", "named", "names", "new head", "takes office", "assumes", "steps down", "resigns",
                       "dies", "died", "obituary"]


def profiel_of_vacature(item) -> bool:
    """Een vacature of een persoonsprofiel zonder nieuwswaarde?"""
    titel = item.get("title") or ""
    tl, tekst = titel.lower(), (item.get("summary") or "").lower()
    pad = urllib.parse.urlparse(item.get("url") or "").path
    nieuws = any(w in tl or w in tekst for w in NIEUWS_OVER_PERSOON)
    if any(w in tl for w in VACATURE_WOORDEN):
        return True
    nieuwspad = re.search(r"/(?:news|events?|press|stories|articles?)/", pad, re.I)   # bijv. /staff/events/...
    if VACATURE_PAD.search(pad) or (PROFIEL_PAD.search(pad) and not nieuwspad) or BIO_TITEL.match(titel) \
            or any(w in tl for w in BIO_WOORDEN):
        return not nieuws
    return False


def _term_re(term: str) -> re.Pattern:
    """Heel woord; een meervoud-s of -es mag. Hoofdletters = exact zo geschreven."""
    hoofd = any(c.isupper() for c in term)
    staart = r"(?:s|es)?" if term[-1].isalpha() and not hoofd else ""
    begin = r"(?<![\w])" if term[0].isalnum() else ""
    eind = r"(?![\w])" if term[-1].isalnum() else ""
    return re.compile(begin + re.escape(term) + staart + eind, 0 if hoofd else re.I)


_TERMEN_RE = [(g, w, _term_re(w)) for g, ws in TERMEN.items() for w in ws]
_ZOEK_CACHE: dict = {}


def eigen_zoektermen(feed_label: str) -> list:
    """De termen waarop deze bron zelf zoekt (Google Alerts en Google News)."""
    if feed_label in _ZOEK_CACHE:
        return _ZOEK_CACHE[feed_label]
    termen = list(ALERT_ZOEKTERMEN.get(feed_label, []))
    for feed in FEEDS:
        if feed["label"] != feed_label:
            continue
        for k in feed.get("urls") or [feed.get("url", "")]:
            if not is_gnews(k):
                continue
            q = urllib.parse.parse_qs(urllib.parse.urlparse(k if isinstance(k, str) else k["url"]).query).get("q", [""])[0]
            q = re.sub(r"\bsite:\S+", " ", q)
            termen += re.findall(r'"([^"]+)"', q)
            termen += [w for w in re.sub(r'"[^"]*"', " ", q).split() if w not in ("OR", "AND") and len(w) > 1]
    _ZOEK_CACHE[feed_label] = [t.lower() for t in termen]
    return _ZOEK_CACHE[feed_label]


def _eigen(term: str, eigen: list) -> bool:
    t = term.lower()
    return any(re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", e) or re.search(r"(?<!\w)" + re.escape(e) + r"(?!\w)", t)
               for e in eigen)


def _partner_res() -> list:
    try:
        landen = json.loads(PARTNERS_BESTAND.read_text())["countries"]
    except Exception:
        return []
    return [(code, _term_re(naam)) for code, v in landen.items() for naam in v["names"]]


_PARTNER_RE = _partner_res()


def uitgever_tier(domein: str) -> int:
    for punten, lijst in UITGEVER_TIER.items():
        if _in(domein or "", lijst):
            return punten
    return 0


def score_item(item, feed_label: str) -> int:
    """Relevantie = bron + inhoud + uitgever. item["inhoud"] bewaart het
    inhoudsdeel apart (de open-webfilter en de pagina gebruiken dat)."""
    # Een officiële bron die op Google News terugviel is een zoekopdracht
    # geworden: dan geen bonus voor de naam van die bron.
    bron = 1 if item.get("fallback") else BRONGEWICHT.get(feed_label, 1)
    titel = item.get("title") or ""
    tekst = item.get("summary") or ""
    eigen = eigen_zoektermen(feed_label)
    inhoud = 0
    for gewicht, term, rx in _TERMEN_RE:
        if gewicht > 0 and eigen and _eigen(term, eigen):
            continue
        if rx.search(titel):
            inhoud += gewicht * 2          # titel telt dubbel
        elif rx.search(tekst):
            inhoud += gewicht
    if inhoud > 0 and not GEZONDHEID_RE.search(titel + " " + tekst):
        inhoud = 0
    if inhoud >= PARTNER_MIN_INHOUD and any(rx.search(titel) or rx.search(tekst) for _, rx in _PARTNER_RE):
        inhoud += PARTNER_BONUS
    if profiel_of_vacature(item):
        inhoud -= PROFIEL_STRAF
    item["inhoud"] = inhoud
    # De uitgever telt alleen waar die niet vastligt: Google Alerts, Google News-
    # zoekopdrachten en terugvallers. Bij een eigen feed zit de kwaliteit van de
    # uitgever al in het brongewicht; anders telt Health Policy Watch dubbel.
    open_bron = (feed_label in OPEN_WEB_FEEDS or item.get("fallback") or bool(eigen)
                 or "news.google.com" in (item.get("url") or "") or "gnews" in item)
    tier = uitgever_tier(item.get("domain") or host_van(item.get("url") or "")) if open_bron else 0
    return bron + inhoud + tier


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    txt = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", unescape(txt)).strip()


def unwrap(url: str) -> str:
    """Google Alerts verpakt de echte link in een redirect-parameter."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        for key in ("url", "q"):
            if key in q and q[key][0].startswith("http"):
                return q[key][0].rstrip("'\"")   # Alerts plakken soms een aanhalingsteken achter de link
    except Exception:
        pass
    return url


# ---------------------------------------------------------------------------
# Google News-links. Een Google News-feed geeft geen artikel-URL maar een
# versleutelde omleiding (news.google.com/rss/articles/CBMi...). Oudere ids
# bevatten de echte URL gewoon in de base64; nieuwere ("AU_yqL...") niet, en
# dan vraagt Google News het zelf op bij zijn eigen batchexecute-endpoint.
# Dat kost twee requests per link, dus: alleen voor nieuwe links, een plafond
# per run, en alles wat gelukt is komt in een cache (data/gnews-urls.json).
# ---------------------------------------------------------------------------
GNEWS_CACHE = pathlib.Path("data/gnews-urls.json")
GNEWS_MAX_PER_RUN = 60
GNEWS_PAUZE = 1.0
_GN_ID = re.compile(r"news\.google\.com/(?:rss/)?(?:articles|read)/([A-Za-z0-9_-]+)")


def _gn_base64(gn_id: str) -> str:
    """Oud formaat: de URL staat letterlijk in de protobuf."""
    import base64
    try:
        ruw = base64.urlsafe_b64decode(gn_id + "=" * (-len(gn_id) % 4))
    except Exception:
        return ""
    m = re.search(rb"https?://[\x21-\x7e]+", ruw)
    if not m or m.group(0).startswith(b"https://news.google.com"):
        return ""
    url = m.group(0).decode("ascii", "ignore")
    # In de protobuf volgt soms direct een lengte-byte met nog een AMP-URL erachter.
    return re.split(r"[\x00-\x1f]|\xd2\x01", url)[0]


def _gn_batchexecute(gn_id: str) -> str:
    """Nieuw formaat: handtekening en tijdstempel van de artikelpagina halen
    en daarmee de echte URL opvragen."""
    req = urllib.request.Request(f"https://news.google.com/rss/articles/{gn_id}",
                                 headers={"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        html = r.read().decode("utf-8", "replace")
    sg = re.search(r'data-n-a-sg="([^"]+)"', html)
    ts = re.search(r'data-n-a-ts="([^"]+)"', html)
    if not (sg and ts):
        return ""
    verzoek = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
               '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"%s",%s,"%s"]' % (gn_id, ts.group(1), sg.group(1)))
    body = "f.req=" + urllib.parse.quote(json.dumps([[["Fbv4je", verzoek, None, "generic"]]]))
    req = urllib.request.Request("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                                 data=body.encode(), headers={
                                     "User-Agent": UA,
                                     "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        tekst = r.read().decode("utf-8", "replace")
    deel = json.loads(tekst.split("\n\n", 1)[1])
    url = json.loads(deel[0][2])[1]
    return url if isinstance(url, str) and url.startswith("http") else ""


def los_gnews_op(url: str) -> str:
    """Echte artikel-URL achter een Google News-link, of "" als dat niet lukt."""
    m = _GN_ID.search(url or "")
    if not m:
        return ""
    gevonden = _gn_base64(m.group(1))
    if gevonden:
        return gevonden
    try:
        return _gn_batchexecute(m.group(1))
    except Exception:
        return ""


def laad_gnews_cache() -> dict:
    try:
        return json.loads(GNEWS_CACHE.read_text())
    except Exception:
        return {}


def los_gnews_links_op(items: list, cache: dict) -> tuple[int, int]:
    """Vervangt Google News-links door de echte URL (in place). Geeft
    (opgelost uit cache of nieuw, mislukt) terug. Een mislukte link blijft
    gewoon de Google-link: die werkt in de browser ook."""
    nieuw = mislukt = 0
    vandaag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for item in items:
        url = item.get("url") or ""
        if "news.google.com" not in url:
            continue
        hit = cache.get(url)
        if hit is None and nieuw + mislukt < GNEWS_MAX_PER_RUN:
            echt = los_gnews_op(url)
            time.sleep(GNEWS_PAUZE)
            hit = cache[url] = {"url": echt, "seen": vandaag}
            if echt:
                nieuw += 1
            else:
                mislukt += 1
        if hit:
            hit["seen"] = vandaag
            if hit.get("url") and not hit["url"].startswith("https://news.google.com"):
                item["gnews"] = url
                item["url"] = hit["url"]
                item["domain"] = host_van(hit["url"])
    return nieuw, mislukt


def bewaar_gnews_cache(cache: dict) -> None:
    """Houdt alleen links die de afgelopen 30 dagen nog langskwamen. Mislukte
    pogingen (lege url) gaan na 3 dagen weg, zodat ze opnieuw geprobeerd worden."""
    nu = datetime.now(timezone.utc)
    def vers(v, dagen):
        try:
            return nu - datetime.fromisoformat(v["seen"] + "T00:00:00+00:00") <= timedelta(days=dagen)
        except Exception:
            return False
    schoon = {k: v for k, v in cache.items() if vers(v, 30 if v.get("url") else 3)}
    GNEWS_CACHE.write_text(json.dumps(schoon, ensure_ascii=False, separators=(",", ":"), sort_keys=True))


# ---------------------------------------------------------------------------
# Linkhygiëne. De Google Alerts-feeds halen het open web binnen, en daar zit
# af en toe spam, clickbait of een link met een (tijdelijke) sleutel erin.
#   1. Altijd weg: rare schema's, IP-adressen, inloggegevens in de URL,
#      link-shorteners, goedkope spam-TLD's, pre-signed cloud-URL's (die
#      bevatten een token en zijn na een uur dood) en de BLOKLIJST.
#   2. Alleen bij open-web-feeds: social media weg (behalve LinkedIn), en
#      onbekende domeinen zakken VERTROUWD_STRAF punten in de ranking.
# Een domein vertrouwen of blokkeren = één regel in de lijsten hieronder.
# Matching is op achtervoegsel: "who.int" dekt ook "emro.who.int".
# ---------------------------------------------------------------------------
OPEN_WEB_FEEDS = {"WHO Alert", "Health Emergency", "Global Health"}

BLOKLIJST = {
    "kalkine.com.au", "kalkinemedia.com", "goal.com", "unilad.com",
    "tradingview.com", "indeed.com", "apps.apple.com",
}

SOCIAL = {
    "facebook.com", "fb.com", "instagram.com", "x.com", "twitter.com",
    "youtube.com", "youtu.be", "tiktok.com", "threads.net", "reddit.com",
    "pinterest.com", "bsky.app", "t.me", "telegram.me", "whatsapp.com",
}  # LinkedIn mag blijven (daar posten instituten zelf), maar zakt: zie LAGE_WAARDE

# Domeinen die mogen blijven maar flink zakken in de ranking: meestal persoonlijke
# posts, zelden nieuws. Een sterk relevant bericht kan nog steeds de top 30 halen.
LAGE_WAARDE = {"linkedin.com": 8}

SHORTENERS = {
    "bit.ly", "tinyurl.com", "t.co", "ow.ly", "buff.ly", "rebrand.ly",
    "is.gd", "cutt.ly", "shorturl.at", "tiny.cc", "lnkd.in", "goo.gl",
}

SPAM_TLDS = {
    "xyz", "top", "click", "loan", "work", "gq", "tk", "ml", "cf", "ga",
    "icu", "buzz", "cam", "rest", "monster", "cfd", "sbs", "quest", "bond",
    "zip", "mov", "win", "bid", "stream", "download", "racing", "review",
}

VERTROUWD = {
    # VN, overheden, EU, kennisinstituten
    "who.int", "un.org", "unicef.org", "unaids.org", "worldbank.org", "imf.org",
    "europa.eu", "ecdc.europa.eu", "cdc.gov", "nih.gov", "rivm.nl", "rijksoverheid.nl",
    "africacdc.org", "gavi.org", "theglobalfund.org", "unitaid.org", "cepi.net",
    "gatesfoundation.org", "wellcome.org", "msf.org", "icrc.org", "ifrc.org",
    "reliefweb.int", "paho.org", "chp.gov.hk", "nhs.uk", "gov.uk",
    # wetenschap
    "thelancet.com", "bmj.com", "nature.com", "science.org", "nejm.org",
    "jamanetwork.com", "plos.org", "cell.com", "sciencedirect.com", "springer.com",
    "wiley.com", "frontiersin.org", "mdpi.com", "dovepress.com", "medrxiv.org",
    "biorxiv.org", "eurosurveillance.org", "sciencedaily.com", "news-medical.net",
    "medicalxpress.com", "cidrap.umn.edu", "promedmail.org", "thinkglobalhealth.org",
    # nieuws
    "reuters.com", "apnews.com", "bbc.co.uk", "bbc.com", "theguardian.com",
    "nytimes.com", "washingtonpost.com", "ft.com", "economist.com", "bloomberg.com",
    "politico.eu", "politico.com", "euractiv.com", "rapporteur.com", "devex.com", "statnews.com",
    "npr.org", "aljazeera.com", "france24.com", "dw.com", "lemonde.fr",
    "telegraph.co.uk", "independent.co.uk", "cbc.ca", "abc.net.au", "news.sky.com",
    "theglobeandmail.com", "smithsonianmag.com", "time.com", "axios.com",
    "healthpolicy-watch.news", "genevahealthfiles.com", "nos.nl", "nrc.nl",
    "volkskrant.nl", "trouw.nl", "scmp.com", "thehindu.com", "indianexpress.com",
    "timesofindia.indiatimes.com", "hindustantimes.com", "thejakartapost.com",
    "tempo.co", "dailymaverick.co.za", "news24.com", "nation.africa",
    "theeastafrican.co.ke", "allafrica.com", "chinadaily.com.cn", "kff.org",
    "kffhealthnews.org", "fiercepharma.com", "firstwordpharma.com", "endpts.com",
    "outbreaknewstoday.substack.com", "ourworldindata.org",
    "pbs.org", "doctorswithoutborders.org", "eurekalert.org", "medscape.com",
    "medpagetoday.com", "academic.oup.com", "royalsocietypublishing.org",
    "the-scientist.com", "passblue.com", "annalsofglobalhealth.org", "ijhpm.com",
    "nigeriahealthwatch.com", "thetimes.com", "observer.co.uk", "ctvnews.ca",
    "usnews.com", "iol.co.za", "deccanherald.com", "gulfnews.com",
    "koreajoongangdaily.com", "projecthope.org", "directrelief.org", "oas.org",
    "ejiltalk.org", "theregreview.org", "cureus.com", "pfizer.com", "astrazeneca.com",
}

VERTROUWD_STRAF = 3   # heft precies het brongewicht van de Alerts-feeds op
_IP = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$|^\[?[0-9a-f:]+\]?$")
_PRESIGNED = ("x-amz-signature", "x-amz-security-token", "x-amz-credential",
              "x-goog-signature", "x-goog-credential", "googleaccessid=",
              "sig=", "se=")      # laatste twee: Azure SAS-tokens (samen met sv=)


def host_van(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _in(host: str, lijst) -> bool:
    return any(host == d or host.endswith("." + d) for d in lijst)


def link_oordeel(url: str, open_web: bool) -> tuple[bool, int, str]:
    """(houden?, strafpunten, reden). Reden alleen gevuld bij weggooien."""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False, 0, "onleesbare URL"
    host = host_van(url)
    q = (p.query or "").lower()
    if p.scheme not in ("http", "https") or not host:
        return False, 0, "geen http(s)"
    if "@" in p.netloc:
        return False, 0, "inloggegevens in URL"
    if _IP.match(host):
        return False, 0, "IP-adres"
    if any(k in q for k in _PRESIGNED[:6]) or ("sig=" in q and "sv=" in q):
        return False, 0, "pre-signed URL met token"
    if _in(host, BLOKLIJST):
        return False, 0, "bloklijst"
    if _in(host, SHORTENERS):
        return False, 0, "link-shortener"
    if host.rsplit(".", 1)[-1] in SPAM_TLDS:
        return False, 0, "spam-TLD"
    pad = (p.path or "").lower()
    if re.search(r"/(sponsored|partner|promoted|paid)-?(content|post)s?/", pad):
        return False, 0, "gesponsorde inhoud"
    jaar = re.search(r"/(?:year-)?((?:19|20)\d\d)/", pad)
    if jaar and int(jaar.group(1)) < datetime.now(timezone.utc).year - 1:
        return False, 0, "oud artikel (jaartal in URL)"
    if open_web:
        if _in(host, SOCIAL):
            return False, 0, "social media"
        for d, straf in LAGE_WAARDE.items():
            if _in(host, [d]):
                return True, straf, ""
        overheid = re.search(r"(^|\.)(gov|gouv|go|gob|govt|int|edu|ac)(\.[a-z]{2})?$", host)
        if not (_in(host, VERTROUWD) or overheid):
            return True, VERTROUWD_STRAF, ""
    return True, 0, ""


def iso(entry) -> str:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc).isoformat()
            except Exception:
                pass
    return ""


_laatste_hit: dict = {}          # domein -> tijdstip laatste request
HOST_PAUZE = 3.0                 # standaardpauze tussen requests naar hetzelfde domein
DOMEIN_PAUZE = {                 # uitzonderingen voor strenge uitgevers
    "bmj.com": 15.0,             # limiteert over al hun subdomeinen samen
}


def domein(url: str) -> str:
    """www.bmj.com en gh.bmj.com zijn voor rate limiting hetzelfde domein.
    Daarom knippen we terug naar de laatste twee labels."""
    host = urllib.parse.urlparse(url).netloc.lower()
    delen = host.split(".")
    return ".".join(delen[-2:]) if len(delen) >= 2 else host


def download(url: str, timeout: int = 0) -> bytes:
    """Haalt één URL op. Respecteert een pauze per domein, want BMJ gaf 429
    toen we www.bmj.com en gh.bmj.com vlak achter elkaar aanriepen -- die
    delen één rate limit."""
    host = domein(url)
    pauze = DOMEIN_PAUZE.get(host, HOST_PAUZE)
    wacht = pauze - (time.monotonic() - _laatste_hit.get(host, 0))
    if wacht > 0:
        time.sleep(wacht)

    last = None
    for poging in range(RETRIES + 1):
        _laatste_hit[host] = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9,nl;q=0.8",
                "Cache-Control": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
                ruw = r.read()
                # Sommige servers (rijksoverheid.nl) sturen gzip, ook ongevraagd.
                return gzip.decompress(ruw) if ruw[:2] == b"\x1f\x8b" else ruw
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:                     # rate limit: ruim wachten
                time.sleep(15 * (poging + 1))
            elif e.code in (403, 404):            # zinloos om te herhalen
                raise
            elif poging < RETRIES:
                time.sleep(2 * (poging + 1))
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            last = e
            if poging < RETRIES:
                time.sleep(2 * (poging + 1))
    raise last


def is_gnews(kandidaat) -> bool:
    url = kandidaat if isinstance(kandidaat, str) else kandidaat.get("url", "")
    return url.startswith("https://news.google.com/rss/search")


def gnews_site(kandidaat) -> str:
    """Het domein uit een 'site:'-zoekopdracht, of ""."""
    url = kandidaat if isinstance(kandidaat, str) else kandidaat.get("url", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("q", [""])[0]
    m = re.search(r"\bsite:([a-z0-9.-]+)", q, re.I)
    return m.group(1).lower().removeprefix("www.") if m else ""


# ---------------------------------------------------------------------------
# Bronnen zonder (werkende) RSS: een paar officiële API's. Elke adapter geeft
# dezelfde "entries" terug als feedparser: dicts met title, link, summary,
# date (iso) en eventueel tags. Een kandidaat is dan een dict, bijvoorbeeld
# {"api": "wp", "url": "https://dndi.org/wp-json/wp/v2/news?per_page=12"}.
# ---------------------------------------------------------------------------
def _json(url: str, timeout: int = 0):
    return json.loads(download(url, timeout))


def api_who(kandidaat) -> list:
    """WHO's eigen Sitefinity-API (dezelfde die who.int zelf gebruikt)."""
    basis = kandidaat["basis"]
    uit = []
    for x in _json(kandidaat["url"]).get("value", []):
        titel = x.get("OverrideTitle") if x.get("UseOverrideTitle") and x.get("OverrideTitle") else x.get("Title")
        pad = x.get("ItemDefaultUrl") or ("/" + (x.get("UrlName") or ""))
        uit.append({"title": titel or "", "link": basis + pad, "summary": x.get("Summary") or "",
                    "date": (x.get("PublicationDateAndTime") or "").replace("Z", "+00:00")})
    return uit


def api_wp(kandidaat) -> list:
    """WordPress REST-API, voor sites waarvan de RSS leeg of geblokkeerd is."""
    uit = []
    for x in _json(kandidaat["url"], kandidaat.get("timeout", 0)):
        uit.append({"title": (x.get("title") or {}).get("rendered", ""), "link": x.get("link", ""),
                    "summary": (x.get("excerpt") or {}).get("rendered", ""),
                    "date": (x.get("date_gmt") or "") + ("+00:00" if x.get("date_gmt") else "")})
    return uit


def api_crossref(kandidaat) -> list:
    """Nieuwste artikelen van een tijdschrift via Crossref (op ISSN). Voor
    Eurosurveillance, waarvan de site achter een Cloudflare-uitdaging zit."""
    uit = []
    for x in _json(kandidaat["url"]).get("message", {}).get("items", []):
        delen = ((x.get("published") or x.get("issued") or {}).get("date-parts") or [[]])[0]
        datum = "-".join(f"{d:02d}" for d in delen) if len(delen) == 3 else ""
        uit.append({"title": " ".join(x.get("title") or []),
                    "link": kandidaat.get("basis", "https://doi.org/") + x.get("DOI", ""),
                    "summary": x.get("abstract") or "",
                    "date": datum + "T00:00:00+00:00" if datum else ""})
    return uit


def api_reliefweb(kandidaat) -> list:
    """ReliefWeb API v2. Vraagt een goedgekeurde appname (gratis aan te vragen,
    zie README); zonder secret RELIEFWEB_APPNAME slaan we deze kandidaat over."""
    import os
    app = os.environ.get("RELIEFWEB_APPNAME", "").strip()
    if not app:
        raise ValueError("geen RELIEFWEB_APPNAME")
    url = kandidaat["url"].replace("{appname}", urllib.parse.quote(app))
    uit = []
    for x in _json(url).get("data", []):
        f = x.get("fields", {})
        bron = ", ".join(s.get("shortname", "") for s in f.get("source", [])[:2])
        uit.append({"title": f.get("title", ""), "link": f.get("url_alias") or f.get("url", ""),
                    "summary": bron, "date": (f.get("date") or {}).get("original", "")})
    return uit


def api_ecdc_events(kandidaat) -> list:
    """ECDC's pagina 'Public health events' (dagelijks, zonder RSS). Elke update van
    een gebeurtenis heeft een eigen URL (.../<gebeurtenis>/<datum>): we nemen per
    gebeurtenis alleen de nieuwste en geven het nummer mee als 'reeks'."""
    html_ = download(kandidaat["url"]).decode("utf-8", "replace")
    uit, gezien = [], set()
    for blok in html_.split('data-component-id="zika:card"')[1:]:
        m = re.search(r'ecdc-card__title[^>]*>\s*<a href="(/en/public-health-events/([^"/]+)/[^"]+)"[^>]*>(.*?)</a>', blok, re.S)
        d = re.search(r'<time datetime="([^"]+)"', blok)
        if not m or not d or m.group(2) in gezien:
            continue
        gezien.add(m.group(2))
        tekst = re.search(r'ecdc-card__description[^>]*>(.*?)</div>', blok, re.S)
        uit.append({"title": strip_html(m.group(3)), "link": kandidaat["basis"] + m.group(1),
                    "summary": tekst.group(1) if tekst else "", "reeks": "ecdc:" + m.group(2),
                    # Overal staat 12:00 als tijd: het is een datum zonder tijdstip.
                    "date": d.group(1)[:10] + "T00:00:00+00:00"})
    return uit


API = {"who": api_who, "wp": api_wp, "crossref": api_crossref, "reliefweb": api_reliefweb,
       "ecdc_events": api_ecdc_events}


def entries_van(kandidaat) -> list:
    if isinstance(kandidaat, dict) and kandidaat.get("api"):
        return API[kandidaat["api"]](kandidaat)
    url = kandidaat if isinstance(kandidaat, str) else kandidaat["url"]
    ruw = download(url)
    parsed = feedparser.parse(ruw)
    if not parsed.entries and b"<html" in ruw[:600].lower():
        raise ValueError("HTML in plaats van een feed")
    uit = []
    for e in parsed.entries or []:
        uit.append({"title": e.get("title", ""), "link": e.get("link") or "",
                    "summary": e.get("summary") or (e.get("content", [{}])[0].get("value") if e.get("content") else ""),
                    "date": iso(e), "tags": [t.get("term", "") for t in e.get("tags", [])],
                    "source": e.get("source", {})})
    return uit


STIL_DAGEN = 45   # zo lang niets nieuws: de pagina meldt de bron als stilgevallen


def _moment(s: str) -> datetime:
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def harvest(feed) -> tuple[list, dict]:
    """Probeert de kandidaten op volgorde. De eerste die bruikbare items
    oplevert wint. Zo overleeft een bron een verhuisde feed-URL, en hebben
    de Cloudflare-sites een Google News-vangnet.

    Geeft (items, status) terug. status["fallback"] is True als een officiële
    bron het niet deed en we op Google News terugvielen: dat telt als een
    zwakke bron (gewicht 1, nooit URGENT) en de pagina toont hem oranje."""
    kandidaten = feed.get("urls") or [feed["url"]]
    zoekbron = is_gnews(kandidaten[0])           # een Google News-zoekopdracht by design
    fouten = []
    for n, kandidaat in enumerate(kandidaten):
        try:
            entries = entries_van(kandidaat)
            if isinstance(kandidaat, dict) and kandidaat.get("tags"):
                # Algemene feed (heel Euractiv, heel Politico): alleen de gezondheidsstukken.
                # Nul treffers is dan gewoon een rustig uur, geen reden om terug te vallen.
                if not any(e.get("tags") for e in entries):
                    raise ValueError("feed heeft geen tags om op te filteren")
                wil = [t.lower() for t in kandidaat["tags"]]
                entries = [e for e in entries if any(w in t.lower() for t in e.get("tags", []) for w in wil)]
                if not entries:
                    return [], {"ok": True, "msg": "0 items (geen gezondheidsstukken dit uur)", "cat": feed["cat"],
                                "via": n + 1, "fallback": False}
            if not entries:
                raise ValueError("0 entries")

            site = gnews_site(kandidaat)
            # Terugval = Google News staat in voor een officiële bron: ofwel na een
            # mislukte eigen feed, ofwel een 'site:'-zoekopdracht op die bron.
            terugval = is_gnews(kandidaat) and (not zoekbron or bool(site))
            items, buiten_site = [], 0
            for e in entries[:MAX_PER_FEED]:
                title = strip_html(e.get("title", ""))
                # Google News hangt " - Uitgever" achter elke kop. De bron
                # staat al apart in het <source>-element, dus knip dat eraf.
                bron = e.get("source") or {}
                bron_el = bron.get("title", "")
                if bron_el and title.endswith(" - " + bron_el):
                    title = title[: -(len(bron_el) + 3)].strip()
                link = unwrap((e.get("link") or "").strip())
                if not title or not link.startswith("http"):
                    continue
                if re.search(r"\[(promoted|sponsored)( content)?\]|^sponsored:", title, re.I):
                    continue
                if re.match(r"(sign in|log ?in|register|subscribe|my account|page not found|404)\b", title, re.I):
                    continue                      # inlog- en foutpagina's uit 'site:'-zoekopdrachten
                dom = host_van(bron.get("href") or "") if "news.google.com" in link else host_van(link)
                if site and not _in(dom, [site]):
                    buiten_site += 1              # 'site:who.int' leverde een stuk van elders
                    continue
                if site and len(title.split()) < 5:
                    continue                      # 'Contact us', 'All Jobs', 'Our governance': pagina's, geen nieuws
                if feed.get("alleen_gezondheid") and not GEZONDHEID_RE.search(title + " " + strip_html(e.get("summary") or "")):
                    continue                      # brede bron (de hele Raad van de EU): alleen gezondheid
                src = strip_html(bron_el) if bron_el else feed["label"]
                item = {
                    "title":   title[:180],
                    "url":     link,
                    "src":     src,
                    "feed":    feed["label"],
                    "cat":     feed["cat"],
                    "date":    e.get("date") or "",
                    "summary": strip_html(e.get("summary") or "")[:300],
                    "domain":  dom,
                }
                if terugval:
                    item["fallback"] = True
                if e.get("reeks"):
                    item["reeks"] = e["reeks"]
                item["score"] = score_item(item, feed["label"])
                items.append(item)
            if not items:
                raise ValueError("entries zonder bruikbare titel/link" +
                                 (f" ({buiten_site} van buiten {site})" if buiten_site else ""))

            msg = f"{len(items)} items" + ("" if n == 0 else f" (via kandidaat {n + 1})")
            if buiten_site:
                msg += f", {buiten_site} van buiten {site} weg"
            status = {"ok": True, "msg": msg, "cat": feed["cat"], "via": n + 1, "fallback": terugval}
            if zoekbron and not site:
                status["search"] = True
            # Een feed kan prima antwoorden en toch dood zijn (het ECDC-weekrapport
            # bleef twee maanden 'OK' met oud nieuws). Daarom ook de nieuwste datum.
            nieuwste = max((i["date"] for i in items if i["date"]), key=_moment, default="")
            if nieuwste:
                status["newest"] = nieuwste[:10]
                if datetime.now(timezone.utc) - _moment(nieuwste) > timedelta(days=STIL_DAGEN):
                    status["stale"] = True
            if fouten:
                status["errors"] = " | ".join(fouten)[:300]
            return items, status
        except Exception as e:
            fouten.append(f"[{n + 1}] {type(e).__name__}: {e}"[:160])
    raise RuntimeError(" | ".join(fouten))


def load_previous() -> list:
    if not OUT.exists():
        return []
    try:
        return json.loads(OUT.read_text()).get("items", [])
    except Exception:
        return []


def archive_rows():
    """Alle regels uit alle maandbestanden, oudste maand eerst."""
    for pad in sorted(ARCHIVE_DIR.glob("*.csv")):
        try:
            with pad.open(newline="", encoding="utf-8-sig") as f:
                yield from csv.DictReader(f)
        except Exception as e:
            print(f"  {pad} onleesbaar, overgeslagen: {e}", file=sys.stderr)


def write_archive_index() -> None:
    maanden = []
    for pad in sorted(ARCHIVE_DIR.glob("*.csv"), reverse=True):
        with pad.open(newline="", encoding="utf-8-sig") as f:
            rows = max(0, sum(1 for _ in f) - 1)
        maanden.append({"month": pad.stem, "file": pad.name, "rows": rows, "bytes": pad.stat().st_size})
    ARCHIVE_INDEX.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "columns": ARCHIVE_COLS,
        "months": maanden,
    }, indent=1))


def append_archive(items) -> int:
    """Append-only dagboek van alles wat langskwam, één bestand per maand.
    Dedupe op URL over alle maanden, zodat een item dat drie dagen in een feed
    blijft staan maar één regel krijgt. utf-8-sig omdat Excel anders de
    accenten sloopt."""
    seen = {row.get("url", "") for row in archive_rows()}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    nieuw = [i for i in items if i.get("url") and i["url"] not in seen]

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    pad = ARCHIVE_DIR / f"{today[:7]}.csv"
    write_header = not pad.exists()
    with pad.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(ARCHIVE_COLS)
        for i in nieuw:
            w.writerow([today, (i.get("date") or "")[:10], i.get("cat", ""),
                        i.get("src", ""), i.get("feed", ""), i.get("title", ""),
                        i.get("url", "")])
    write_archive_index()
    return len(nieuw)


# ---------------------------------------------------------------------------
# Ontdubbelen. Hetzelfde bericht komt vaak via meerdere feeds binnen, onder
# een andere URL en met een net andere kop: afgekapt ("..."), met " - Uitgever"
# erachter, "U.S." tegen "US", "Congo" tegen "DRC", of in een andere volgorde
# ("WHO chief: X" tegen "X: WHO chief"). Daarom vergelijken we de inhouds-
# woorden van de kop, niet de letterlijke tekst.
# ---------------------------------------------------------------------------
STOPWOORDEN = set("""a an the of in on at to for from by with and or as is are was were be been being
its it this that these those after amid over into than about how what why when will can could may might
would should has have had says said say via per""".split())

LANDNAMEN = [
    (r"\b(?:the )?democratic republic of (?:the )?congo\b|\bdr ?congo\b|\bdrc\b"
     r"|\b(?:the )?republic of (?:the )?congo\b", "congo"),
    (r"\bturkiye\b", "turkey"), (r"\bcote d ?ivoire\b", "ivory coast"), (r"\bkiev\b", "kyiv"),
    (r"\bczech republic\b", "czechia"), (r"\bburma\b", "myanmar"), (r"\bholland\b", "netherlands"),
    (r"\bmonkeypox\b", "mpox"), (r"\bcovid 19\b|\bsars cov 2\b", "covid"),
    (r"\bunited states(?: of america)?\b|\busa\b", "us"),
    (r"\b(?:the )?united kingdom\b|\b(?:great )?britain\b", "uk"),
    (r"\b(?:the )?united nations\b", "un"),
    (r"\b(?:the )?european union\b", "eu"),
    (r"\bworld health organi[sz]ation\b", "who"),
]
# Rangtelwoorden tellen als getallen: 'sixth meeting' en 'ninth meeting' zijn
# verschillende vergaderingen. "one" bewust niet (One Health).
GETALWOORDEN = dict(zip(
    "two three four five six seven eight nine ten eleven twelve".split(), map(str, range(2, 13))))
GETALWOORDEN.update(zip(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(),
    map(str, range(1, 13))))
# Woorden die een bericht definiëren. Heeft elke kop er een die de andere mist
# ('mpox' tegen 'cholera', 'Kenya' tegen 'Uganda'), dan zijn het verschillende
# berichten, hoe gelijk de rest van de kop ook is.
_ZIEKTEN = """ebola marburg mpox monkeypox cholera measles polio poliovirus dengue malaria tuberculosis tb
hiv aids covid sars mers coronavirus influenza flu h5n1 h5n5 h7n9 h1n1 h3n2 avian nipah zika chikungunya
oropouche lassa plague anthrax rabies diphtheria pertussis meningitis typhoid hepatitis yellow rift crimean
hantavirus legionella salmonella listeria norovirus rotavirus rsv mumps rubella smallpox varicella leprosy
scabies trachoma schistosomiasis leishmaniasis onchocerciasis filariasis chagas yaws dracunculiasis"""
_LANDEN = """afghanistan albania algeria angola argentina armenia australia austria azerbaijan bahamas bahrain
bangladesh barbados belarus belgium belize benin bhutan bolivia bosnia botswana brazil brunei bulgaria burkina
burundi cambodia cameroon canada chad chile china colombia comoros congo croatia cuba cyprus czechia czech
denmark djibouti dominica dominican ecuador egypt salvador eritrea estonia eswatini ethiopia fiji finland
france gabon gambia georgia germany ghana greece guatemala guinea guyana haiti honduras hungary iceland india
indonesia iran iraq ireland israel italy ivory jamaica japan jordan kazakhstan kenya kiribati korea kosovo
kuwait kyrgyzstan laos latvia lebanon lesotho liberia libya lithuania luxembourg madagascar malawi malaysia
maldives mali malta mauritania mauritius mexico micronesia moldova mongolia montenegro morocco mozambique
myanmar namibia nepal netherlands dutch zealand nicaragua niger nigeria macedonia norway oman pakistan palau
palestine gaza panama papua paraguay peru philippines poland portugal qatar romania russia rwanda samoa saudi
senegal serbia seychelles sierra singapore slovakia slovenia somalia sudan spain lanka suriname sweden
switzerland syria taiwan tajikistan tanzania thailand timor togo tonga trinidad tunisia turkey turkiye
turkmenistan tuvalu uganda ukraine emirates uae uk us uruguay uzbekistan vanuatu venezuela vietnam yemen
zambia zimbabwe africa asia europe americas caribbean pacific"""
_UITGEVER = re.compile(r"\s+[-|–—]\s+([^-|–—]{2,60})$")
_AFGEKAPT = re.compile(r"(\.\.\.|…)\s*$")
_ALGEMEEN_LABEL = {"com", "org", "net", "gov", "int", "edu", "www", "news", "co", "ac", "go"}
_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|ref_|cmpid$|ito$|at_|rss$|cid$|smid$|taid$)", re.I)


def canon_url(url: str) -> str:
    """URL zonder tracking-parameters, fragment, www. en slash aan het eind."""
    try:
        p = urllib.parse.urlparse(url or "")
    except Exception:
        return url or ""
    url = (url or "").rstrip("'\"")
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return url
    host = host_van(url)
    if host == "news.google.com":
        return url                            # het pad is een ondoorzichtige id
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    pad = re.sub(r"/amp$", "", p.path.rstrip("/")) or "/"
    return host + pad + ("?" + urllib.parse.urlencode(sorted(q)) if q else "")


def zonder_uitgever(titel: str, url: str = "", src: str = "", domein: str = "") -> str:
    """Knipt ' - Uitgever' van de kop, maar alleen als dat stuk echt de
    uitgever is (past bij het domein of de bronnaam). Zo blijft het land in
    'Ebola disease - Democratic Republic of the Congo' (WHO DON) gewoon staan."""
    m = _UITGEVER.search(titel or "")
    if not m:
        return titel or ""
    staart = m.group(1).lower()
    compact = re.sub(r"[^a-z0-9]+", "", staart)
    woorden = set(re.findall(r"[a-z0-9]+", staart))
    labels = set()
    for host in {host_van(url), domein or ""} - {"", "news.google.com"}:
        labels |= {l for l in host.split(".") if len(l) >= 3 and l not in _ALGEMEEN_LABEL}
    bron = re.sub(r"[^a-z0-9]+", "", (src or "").lower())
    uitgever = (bron and bron == compact) or any(
        l in woorden or l == compact or (len(l) >= 4 and l in compact) or (len(compact) >= 4 and compact in l)
        for l in labels)
    return titel[: m.start()] if uitgever else titel


def kopwoorden(titel: str, url: str = "", src: str = "", domein: str = "") -> list:
    t = zonder_uitgever(titel, url, src, domein).strip()
    afgekapt = bool(_AFGEKAPT.search(t))
    t = _AFGEKAPT.sub("", t)
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\b((?:[a-z]\.){1,3}[a-z])\.?(?![a-z])", lambda m: m.group(1).replace(".", ""), t)  # u.s. -> us
    t = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", t)        # 6th -> 6
    t = re.sub(r"[^a-z0-9]+", " ", t)
    for patroon, vervang in LANDNAMEN:
        t = re.sub(patroon, vervang, t)
    woorden = t.split()
    if afgekapt and woorden and not re.search(r"\s(\.\.\.|…)\s*$", titel or ""):
        woorden = woorden[:-1]                # midden in een woord afgekapt ("Glob...")
    return [_stam(w) for w in woorden if w not in STOPWOORDEN]


def _stam(w: str) -> str:
    w = GETALWOORDEN.get(w, w)
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]                            # pandemics ~ pandemic
    return w


ZIEKTEWOORDEN = {_stam(w) for w in _ZIEKTEN.split()}
SLEUTELWOORDEN = {_stam(w) for w in (_ZIEKTEN + " " + _LANDEN).split()}


def titel_sleutel(titel: str, url: str = "", src: str = "", domein: str = "") -> str:
    """Kop als gesorteerde set inhoudswoorden; leeg als hij te kort is om op te vertrouwen."""
    woorden = sorted(set(kopwoorden(titel, url, src, domein)))
    return " ".join(woorden) if len(woorden) >= 4 else ""


def eigennamen(titel: str, url: str = "", src: str = "", domein: str = "") -> frozenset:
    """Woorden die midden in een kop met een hoofdletter staan (Stearns,
    Hamilton). Alleen bij koppen in zinsopbouw: in Title Case Heeft Elk Woord
    Een Hoofdletter en zie je niet wat een naam is."""
    woorden = re.findall(r"[^\W\d_][\w'’.-]*", zonder_uitgever(titel or "", url, src, domein))
    if len(woorden) < 4:
        return frozenset()
    hoofd = [w for w in woorden[1:] if w[0].isupper()]
    if len(hoofd) > 0.5 * (len(woorden) - 1):
        return frozenset()
    return frozenset(k for w in hoofd for k in kopwoorden(w))


def uitgever_van(item: dict) -> str:
    """Wie publiceerde dit? Bij een directe link de host; bij een Google
    News-link (waar de echte URL verborgen zit) de bronnaam."""
    host = host_van(item.get("url") or "")
    if host != "news.google.com":
        return host
    return "src:" + re.sub(r"[^a-z0-9]+", "", (item.get("src") or "").lower())


def handtekening(item: dict) -> dict:
    url = item.get("url") or ""
    host = host_van(url)
    args = (item.get("title", ""), url, item.get("src", ""), item.get("domain", ""))
    reeks = tuple(kopwoorden(*args))
    woorden = frozenset(reeks)
    return {"reeks": reeks,
            "woorden": woorden,
            "namen": eigennamen(*args),
            "getallen": frozenset(w for w in woorden if w.isdigit()),
            "uitgever": uitgever_van(item),
            "url": canon_url(url)}


def zelfde_bericht(a: dict, b: dict) -> bool:
    if a["url"] == b["url"]:
        return True
    if (not a["url"].startswith("https://news.google.com") and a["reeks"] == b["reeks"] and len(a["reeks"]) >= 8 and a["uitgever"] == b["uitgever"]
            and re.findall(r"\d+", a["url"]) == re.findall(r"\d+", b["url"])
            and difflib.SequenceMatcher(None, a["url"], b["url"]).ratio() >= 0.95):
        return True       # zelfde kop, zelfde outlet, URL op een tikfout na gelijk (gecorrigeerde slug)
    if a["uitgever"] and a["uitgever"] == b["uitgever"]:
        return False      # zelfde uitgever, andere pagina: een vervolg in een reeks (WHO DON's houden vaak dezelfde kop)
    if a["getallen"] and b["getallen"] and a["getallen"] != b["getallen"]:
        return False      # situation report 12 vs 13, of een ander dodental
    A, B = a["woorden"], b["woorden"]
    alleen_a, alleen_b = A - B, B - A
    if alleen_a & SLEUTELWOORDEN and alleen_b & SLEUTELWOORDEN:
        return False      # andere ziekte of ander land
    if len(alleen_a) == len(alleen_b) == 1 and alleen_a <= a["namen"] and alleen_b <= b["namen"]:
        return False      # precies één naam verwisseld: 'Stearns County jail' tegen 'Hamilton County jail'
    klein = min(len(A), len(B))
    if klein < 4:
        return False
    gedeeld = len(A & B)
    if gedeeld / len(A | B) >= 0.7:
        return True
    # De ene kop zit (bijna) helemaal in de andere: afgekapt, of er staat een
    # label voor ("STAT+:", "[Articles]"). Maar 'Ninth meeting of the IGWG' is
    # niet hetzelfde als 'DG's opening remarks at the Ninth meeting of the IGWG':
    # dan moet de korte het begin van de lange zijn, of de lange mag maar een
    # paar woorden extra hebben.
    if klein < 6 or gedeeld / klein < 0.9:
        return False
    kort, lang = sorted((a["reeks"], b["reeks"]), key=len)
    return len(B if len(A) == klein else A) - klein <= 3 or lang[:len(kort)] == kort


def past_in_groep(h: dict, leden: list) -> bool:
    """Lijkt op minstens één lid, en botst met geen enkel lid: een andere
    pagina van dezelfde uitgever in de groep betekent een ander bericht, ook
    als het via de kopie van een derde site toch op de groep lijkt."""
    if any(h["uitgever"] and h["uitgever"] == lid["uitgever"] and h["url"] != lid["url"]
           and not zelfde_bericht(h, lid) for lid in leden):
        return False
    return any(zelfde_bericht(h, lid) for lid in leden)


def kwaliteit(item: dict) -> tuple:
    """Welke versie van een dubbel bericht tonen we?"""
    host = host_van(item.get("url") or "")
    titel = zonder_uitgever((item.get("title") or "").strip(), item.get("url", ""),
                            item.get("src", ""), item.get("domain", "")).strip()
    return (not (_in(host, SOCIAL) or _in(host, LAGE_WAARDE)),                           # nieuwsbericht boven een Facebook- of LinkedIn-post
            host != "news.google.com",                       # directe link boven de Google-omweg
            titel == unicodedata.normalize("NFKC", titel),   # gewone letters, geen 𝐯𝐞𝐭𝐭𝐞 unicode
            not _AFGEKAPT.search(titel),                     # volledige kop boven afgekapte
            BRONGEWICHT.get(item.get("feed", ""), 1),
            min(len(titel), 140))


def eerste_publicatie() -> dict:
    """Per kop-sleutel de publicatiedagen uit het archief. Zo komt een bericht
    dat dagen later onder een nieuwe URL opduikt niet opnieuw als 'vers' bovenaan."""
    oudste = {}
    for row in archive_rows():
        url = row.get("url", "")
        sleutel = titel_sleutel(row.get("title", ""), url, row.get("source", ""))
        dag = (row.get("published") or "")[:10]
        if not sleutel or len(dag) != 10:
            continue
        uitgever = uitgever_van({"url": url, "src": row.get("source", "")})
        oudste.setdefault(sleutel, []).append((dag, uitgever, canon_url(url)))
    return oudste


def ontdubbel_op_titel(items: list, oudste: dict) -> list:
    """Voegt items samen die hetzelfde bericht zijn (zie zelfde_bericht). Per
    groep tonen we de beste versie (kwaliteit), met de vroegste bekende
    publicatiedatum en de hoogste score van de groep."""
    groepen, woord_index, url_index = [], {}, {}
    for item in items:
        item = dict(item)                     # kopie: het archief houdt zijn eigen data
        h = handtekening(item)

        sleutel = titel_sleutel(item.get("title", ""), item.get("url", ""), item.get("src", ""), item.get("domain", ""))
        dagen = [dag for dag, uitgever, url in oudste.get(sleutel, ())
                 if url == h["url"] or uitgever != h["uitgever"]]
        if dagen:
            vroegste = min(dagen)
            if not item.get("date") or vroegste < item["date"][:10]:
                item["date"] = vroegste + "T00:00:00+00:00"

        kandidaten = Counter()
        for w in h["woorden"]:
            for g in woord_index.get(w, ()):
                kandidaten[g] += 1
        for g in url_index.get(h["url"], ()):
            kandidaten[g] += 1000
        gevonden = next((g for g, n in kandidaten.most_common()
                         if n >= 3 and past_in_groep(h, groepen[g]["leden"])), None)

        if gevonden is None:
            gevonden = len(groepen)
            groepen.append({"item": item, "leden": [h]})
        else:
            groep = groepen[gevonden]
            bewaard = groep["item"]
            datums = [d for d in (bewaard.get("date"), item.get("date")) if d]
            score = max(bewaard.get("score") or 0, item.get("score") or 0)
            if kwaliteit(item) > kwaliteit(bewaard):
                bewaard = groep["item"] = item
            bewaard["date"] = min(datums) if datums else bewaard.get("date", "")
            bewaard["score"] = score
            groep["leden"].append(h)
        for w in h["woorden"]:
            woord_index.setdefault(w, set()).add(gevonden)
        url_index.setdefault(h["url"], set()).add(gevonden)
    return [g["item"] for g in groepen]


# ---------------------------------------------------------------------------
# Verhalen. Na het ontdubbelen per kop blijven er nog vaak tien outlets over
# die hetzelfde nieuws brengen met een eigen kop ('US loses measles elimination
# status' bij Guardian, ABC, NPR, CBC ...). Die bundelen we tot één verhaal: het
# best scorende item wordt de kaart ("lead"), de rest gaat erin als "also".
# Losser dan zelfde_bericht, maar alleen op woorden die iets zeggen: wat in
# meer dan 1% van alle archiefkoppen staat (health, WHO, outbreak, 2026) telt
# niet als gedeeld bewijs.
# ---------------------------------------------------------------------------
VERHAAL_DREMPEL   = 0.45   # gewogen woordoverlap, gedeeld door de kortste kop
VERHAAL_MIN_EIGEN = 2      # minstens zoveel gedeelde, niet-algemene woorden
VERHAAL_DAGEN     = 4      # verder uit elkaar is een ander moment
VERHAAL_MAX_ALSO  = 12     # zoveel andere outlets bewaren we per kaart
ALGEMEEN_AANDEEL  = 0.01


def algemene_woorden() -> set:
    tel, n = Counter(), 0
    for row in archive_rows():
        n += 1
        tel.update(set(kopwoorden(row.get("title", ""), row.get("url", ""), row.get("source", ""))))
    return {w for w, k in tel.items() if n and k / n >= ALGEMEEN_AANDEEL}


def _datum(item):
    try:
        return datetime.fromisoformat(item.get("date") or "")
    except Exception:
        return None


def bundel_verhalen(items: list, algemeen: set) -> list:
    """Zet 'lead' (url van de kaart) op de leden en 'also'/'outlets' op de
    kaart. Alles blijft in de lijst; de pagina verbergt de leden."""
    import math
    items = [{k: v for k, v in i.items() if k not in ("lead", "also", "outlets")} for i in items]
    hs = [handtekening(i) for i in items]
    ds = [_datum(i) for i in items]
    df = Counter(w for h in hs for w in h["woorden"])
    n = max(1, len(items))
    idf = {w: math.log(n / k) for w, k in df.items()}
    massa = [sum(idf[w] for w in h["woorden"]) for h in hs]

    def zelfde_verhaal(a, b):
        A, B = hs[a], hs[b]
        if len(A["woorden"]) < 4 or len(B["woorden"]) < 4:
            return False
        if A["url"] == B["url"]:
            return True
        if A["uitgever"] and A["uitgever"] == B["uitgever"]:
            return False                  # een reeks van één uitgever: aparte berichten
        if A["getallen"] and B["getallen"] and not (A["getallen"] & B["getallen"]):
            return False
        if (A["woorden"] - B["woorden"]) & SLEUTELWOORDEN and (B["woorden"] - A["woorden"]) & SLEUTELWOORDEN:
            return False                  # andere ziekte of ander land
        if ds[a] and ds[b] and abs((ds[a] - ds[b]).total_seconds()) > VERHAAL_DAGEN * 86400:
            return False
        gedeeld = A["woorden"] & B["woorden"]
        if sum(1 for w in gedeeld if w not in algemeen and not w.isdigit()) < VERHAAL_MIN_EIGEN:
            return False
        return sum(idf[w] for w in gedeeld) / max(1e-9, min(massa[a], massa[b])) >= VERHAAL_DREMPEL

    ouder = list(range(len(items)))
    def wortel(x):
        while ouder[x] != x:
            ouder[x] = ouder[ouder[x]]
            x = ouder[x]
        return x

    index = {}
    for k, h in enumerate(hs):
        for w in h["woorden"]:
            if w not in algemeen and not w.isdigit():
                index.setdefault(w, []).append(k)
    for k, h in enumerate(hs):
        kandidaten = Counter(j for w in h["woorden"] if w in index for j in index[w] if j > k)
        for j, aantal in kandidaten.items():
            if aantal >= VERHAAL_MIN_EIGEN and wortel(j) != wortel(k) and zelfde_verhaal(k, j):
                ouder[wortel(j)] = wortel(k)

    groepen = {}
    for k in range(len(items)):
        groepen.setdefault(wortel(k), []).append(k)
    for leden in groepen.values():
        if len(leden) < 2:
            continue
        leden.sort(key=lambda k: ((items[k].get("score") or 0), kwaliteit(items[k])), reverse=True)
        kaart = items[leden[0]]
        uitgevers = {hs[leden[0]]["uitgever"]}
        also = []
        for k in leden[1:]:
            items[k]["lead"] = kaart["url"]
            if hs[k]["uitgever"] in uitgevers:
                continue                  # dezelfde outlet twee keer hoeft niet in de lijst
            uitgevers.add(hs[k]["uitgever"])
            src = items[k].get("src") or ""
            if not src or src == items[k].get("feed"):          # Alerts: de feednaam zegt niets
                src = (items[k].get("domain") or host_van(items[k]["url"])).removeprefix("www.")
            also.append({"src": src,
                         "title": items[k].get("title", ""), "url": items[k]["url"]})
        kaart["also"] = also[:VERHAAL_MAX_ALSO]
        kaart["outlets"] = len(uitgevers)
        # Wat veel outlets oppikken, weegt iets zwaarder. Score wordt elke run
        # opnieuw berekend (herbeoordeel), dus dit stapelt niet.
        kaart["score"] = (kaart.get("score") or 0) + (2 if len(uitgevers) >= 6 else 1 if len(uitgevers) >= 3 else 0)
    return items


def herbeoordeel(items: list) -> tuple[list, dict]:
    """Linkcheck en (her)score van elk item, ook van items uit vorige runs: zo
    werkt een nieuwe scoreregel meteen op de hele ribbon. Geeft (schoon, weg)."""
    schoon, weg = [], {}
    for item in items:
        open_web = item.get("feed") in OPEN_WEB_FEEDS
        houden, straf, reden = link_oordeel(item["url"], open_web)
        if not houden:
            weg[reden] = weg.get(reden, 0) + 1
            continue
        item = dict(item)
        item.setdefault("domain", host_van(item["url"]))
        item["score"] = score_item(item, item.get("feed", "")) - straf
        # Google Alerts en andere open-web feeds vangen veel ruis ("medical emergency"
        # van een zanger). Die houden we alleen als de inhoud zelf relevant is.
        if open_web and item.get("inhoud", 0) < MIN_INHOUD_OPEN_WEB:
            weg["open web, te weinig relevant"] = weg.get("open web, te weinig relevant", 0) + 1
            continue
        schoon.append(item)
    return schoon, weg


# ---------------------------------------------------------------------------
# Vandaag: data/brief.json. Vijf verhalen van de laatste 30 uur, gekozen zonder
# AI: hoeveel outlets een verhaal brengen weegt zwaar (dat is de beste maat voor
# internationale impact die we gratis hebben), daarna de relevantiescore.
# Hoogstens twee per onderwerp en één per uitgever, zodat het geen WHO-lijstje
# wordt. Wordt bij elke oogst opnieuw geschreven, dus is altijd vers.
# ---------------------------------------------------------------------------
BRIEF_OUT      = pathlib.Path("data/brief.json")
BRIEF_UREN     = 30
BRIEF_AANTAL   = 5
BRIEF_PER_CAT  = 2
BRIEF_MIN      = 12     # een verhaal bij één outlet moet zelf sterk genoeg zijn; liever 3 goede dan 5 met vulling
# Wetenschappelijke artikelen en blogs die via een Google Alert binnenkomen zijn
# geen nieuws van de dag, tenzij meerdere outlets het brengen.
GEEN_DAGNIEUWS = {
    "nature.com", "thelancet.com", "bmj.com", "plos.org", "cell.com", "sciencedirect.com", "springer.com",
    "wiley.com", "frontiersin.org", "mdpi.com", "dovepress.com", "medrxiv.org", "biorxiv.org", "tandfonline.com",
    "academic.oup.com", "jamanetwork.com", "nejm.org", "sagepub.com", "biomedcentral.com", "cureus.com",
    "researchgate.net", "ssrn.com", "eurosurveillance.org", "blogspot.com", "substack.com", "wordpress.com", "medium.com",
}
CAT_LABEL = {"who": "WHO", "promed": "Outbreaks", "emerg": "Emergency", "global": "Global Health",
             "amr": "AMR", "ntd": "NTDs", "pandemic": "Pandemic accord", "srhr": "SRHR",
             "eu": "EU & NL", "journal": "Journals", "policy": "Policy", "news": "News"}


def brief_bron(i: dict) -> str:
    """'Health Emergency' is de naam van een Google Alert, geen bron: dan het domein."""
    src = i.get("src") or ""
    if i.get("feed") in OPEN_WEB_FEEDS and src == i.get("feed"):
        return (i.get("domain") or host_van(i.get("url") or "")).removeprefix("www.") or src
    return src


def kies_brief(items: list, nu: datetime | None = None) -> list:
    nu = nu or datetime.now(timezone.utc)
    def leeftijd_uren(i):
        try:
            return (nu - datetime.fromisoformat(i.get("date") or "")).total_seconds() / 3600
        except Exception:
            return 1e9
    kandidaten = []
    for i in items:
        if i.get("lead") or not i.get("title") or not re.match(r"^https?://", i.get("url") or ""):
            continue
        if not (0 <= leeftijd_uren(i) <= BRIEF_UREN):
            continue
        extra = len(i.get("also") or [])
        host = i.get("domain") or host_van(i.get("url") or "")
        if (i.get("cat") == "journal" or _in(host, GEEN_DAGNIEUWS)) and extra < 2:
            continue                          # losse artikelen zijn geen nieuws van de dag
        if not extra and (i.get("score") or 0) < BRIEF_MIN:
            continue
        gewicht = (i.get("score") or 0) + 2.5 * min(extra, 6)
        kandidaten.append((gewicht, extra, i))
    kandidaten.sort(key=lambda t: (t[0], t[1], t[2].get("date") or ""), reverse=True)

    gekozen, per_cat, uitgevers, onderwerpen = [], Counter(), set(), []
    for gewicht, extra, i in kandidaten:
        uitgever = (i.get("domain") or host_van(i.get("url") or "") or i.get("src") or "").lower()
        if per_cat[i.get("cat")] >= BRIEF_PER_CAT or (uitgever and uitgever in uitgevers):
            continue
        # Dezelfde ziekte staat er al, en niet duidelijk in een ander land: overslaan.
        w = handtekening(i)["woorden"]
        ziekten, landen = w & ZIEKTEWOORDEN, w & (SLEUTELWOORDEN - ZIEKTEWOORDEN)
        if any(ziekten & z and (not landen or not l or landen & l) for z, l in onderwerpen):
            continue
        onderwerpen.append((ziekten, landen))
        label = CAT_LABEL.get(i.get("cat"), "")
        if extra:
            namen = []
            for a in i.get("also") or []:
                s = a.get("src") or ""
                if s and s != i.get("src") and s not in namen:
                    namen.append(s)
            waarom = f"Covered by {extra + 1} outlets" + (": " + ", ".join(namen[:3]) if namen else "")
            if len(namen) > 3:
                waarom += f" and {len(namen) - 3} more"
        else:
            waarom = f"Top {label} story" if label else "Top story"
            waarom += " of the last day"
        gekozen.append({"title": i["title"], "url": i["url"], "src": brief_bron(i),
                        "cat": i.get("cat") or "", "why": waarom, "outlets": extra + 1})
        per_cat[i.get("cat")] += 1
        if uitgever:
            uitgevers.add(uitgever)
        if len(gekozen) == BRIEF_AANTAL:
            break
    return gekozen


def schrijf_brief(items: list) -> None:
    try:
        keuze = kies_brief(items)
        BRIEF_OUT.write_text(json.dumps({
            "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "method": f"automatic: most widely covered and highest-scored stories of the last {BRIEF_UREN} hours, "
                      f"at most {BRIEF_PER_CAT} per topic and one per publisher",
            "items": keuze,
        }, ensure_ascii=False, indent=1))
        print(f"  vandaag: {len(keuze)} verhalen in {BRIEF_OUT}")
    except Exception as e:                    # de brief mag de oogst nooit breken
        print(f"  vandaag: overgeslagen ({type(e).__name__}: {e})", file=sys.stderr)


def main() -> int:
    fresh, status = [], {}
    for feed in FEEDS:
        try:
            items, st = harvest(feed)
            fresh.extend(items)
            status[feed["label"]] = st
            label = "FALLB" if st.get("fallback") else "OK   "
            print(f"  {label} {feed['label']:<26} {st['msg']}" + (f"   [{st['errors']}]" if st.get("errors") else ""))
        except Exception as e:
            status[feed["label"]] = {"ok": False,
                                     "msg": f"{type(e).__name__}: {e}"[:200],
                                     "cat": feed["cat"]}
            print(f"  FAIL  {feed['label']:<26} {type(e).__name__}: {e}", file=sys.stderr)

    # Veel officiele feeds (ECDC, WHO) geven alleen een datum, geen tijd: dan lijkt
    # een bericht dat 's middags verschijnt bij binnenkomst al 13 uur oud en zakt het
    # meteen uit de verse laag. Bij zulke datum-zonder-tijd-items rekenen we vanaf
    # het moment dat de harvester ze voor het eerst zag.
    vorige = load_previous()
    al_gezien = {i.get("url") for i in vorige}
    nu = datetime.now(timezone.utc)
    # Feeds zonder datum (UNFPA): het moment van eerste waarneming telt, anders
    # blijft zo'n item eeuwig in de cache.
    vorige_datum = {i.get("url"): i.get("date") for i in vorige if i.get("date")}
    for item in fresh:
        if not item.get("date"):
            item["date"] = vorige_datum.get(item.get("url")) or nu.isoformat(timespec="seconds")
    for item in fresh:
        d = item.get("date") or ""
        if item.get("url") in al_gezien or "T00:00:00" not in d:
            continue
        try:
            leeftijd = nu - datetime.fromisoformat(d)
        except Exception:
            continue
        if timedelta(0) <= leeftijd < timedelta(hours=36):
            item["date"] = nu.isoformat(timespec="seconds")

    # Nieuw wint van oud, maar oude items blijven bestaan zolang ze vers zijn.
    # Van een doorlopende reeks (ECDC-gebeurtenis) blijft alleen de nieuwste update.
    nieuwste_van = {i["reeks"]: i["url"] for i in fresh if i.get("reeks")}
    merged, seen = [], set()
    for item in fresh + vorige:
        key = item.get("url")
        if not key or key in seen:
            continue
        if item.get("reeks") in nieuwste_van and nieuwste_van[item["reeks"]] != key:
            continue
        seen.add(key)
        merged.append(item)

    # Google News-links vervangen door de echte artikel-URL (gecachet), vóór de
    # linkcheck: dan zien bloklijst, social-filter en uitgeverstier de echte site.
    gn_cache = laad_gnews_cache()
    opgelost, mislukt = los_gnews_links_op(merged, gn_cache)
    bewaar_gnews_cache(gn_cache)
    nog = sum(1 for i in merged if "news.google.com" in (i.get("url") or ""))
    print(f"  Google News-links: {opgelost} nieuw opgelost, {mislukt} mislukt, {nog} nog niet")
    merged = list({(i.get("url") or ""): i for i in reversed(merged)}.values())[::-1]   # opgelost kan dubbel zijn

    schoon, weg = herbeoordeel(merged)
    if weg:
        print("  weggefilterd: " + ", ".join(f"{n}x {r}" for r, n in sorted(weg.items())))
    merged = schoon
    fresh = [i for i in fresh if link_oordeel(i["url"], i.get("feed") in OPEN_WEB_FEEDS)[0]]

    merged = ontdubbel_op_titel(merged, eerste_publicatie())

    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)
    def recent(i):
        if not i.get("date"):
            return True                      # datum onbekend: laten staan
        try:
            grens = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_PER_CAT.get(i.get("cat"), MAX_AGE_DAYS))
            return datetime.fromisoformat(i["date"]) >= grens
        except Exception:
            return True

    merged = [i for i in merged if recent(i)]
    merged.sort(key=lambda i: i.get("date") or "", reverse=True)
    # Per bron een dak: een brede zoekopdracht mag de cache niet vullen.
    per_feed = Counter()
    merged_cap = []
    for i in merged:                         # al op datum gesorteerd: de nieuwste blijven
        per_feed[i.get("feed")] += 1
        if per_feed[i.get("feed")] <= MAX_IN_CACHE_PER_FEED:
            merged_cap.append(i)
    merged = sorted(merged_cap, key=lambda i: i.get("date") or "", reverse=True)
    # De bovengrens mag de trage onderwerpen niet wegdrukken: die tellen apart.
    traag = [i for i in merged if i.get("cat") in MAX_AGE_PER_CAT]
    rest = [i for i in merged if i.get("cat") not in MAX_AGE_PER_CAT]
    merged = sorted(traag + rest[:max(0, MAX_TOTAL - len(traag))],
                    key=lambda i: i.get("date") or "", reverse=True)
    # ' - Nature' of ' - The Lancet' achter een kop uit een Alert: de bron staat er al bij.
    for i in merged:
        i["title"] = zonder_uitgever(i.get("title") or "", i.get("url") or "", i.get("src") or "", i.get("domain") or "")
    # Ziekten in de kop: de pagina toont per ziekte een beperkt aantal kaarten (PER_ZIEKTE).
    for i in merged:
        i.pop("topics", None)
        ziekten = sorted(handtekening(i)["woorden"] & ZIEKTEWOORDEN)
        if ziekten:
            i["topics"] = ziekten
    merged = bundel_verhalen(merged, algemene_woorden())
    print(f"  verhalen: {sum(1 for i in merged if i.get('also'))} kaarten bundelen "
          f"{sum(1 for i in merged if i.get('lead'))} andere outlets")

    ok = sum(1 for v in status.values() if v["ok"])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "feeds_ok":  ok,
        "feeds_tot": len(FEEDS),
        "status":    status,
        "items":     merged,
    }, ensure_ascii=False, indent=1))
    schrijf_brief(merged)

    toegevoegd = append_archive(fresh)

    print(f"\n{ok}/{len(FEEDS)} feeds OK -> {len(merged)} items in {OUT}")
    print(f"archief: {toegevoegd} nieuwe regels in {ARCHIVE_DIR}/")
    # Nooit falen op een kapotte bron: dan zou de workflow rood staan en de
    # oude feeds.json blijven hangen. Alleen falen als er niets overblijft.
    return 0 if merged else 1


if __name__ == "__main__":
    sys.exit(main())
