"""Shared hotel and room recognition patterns."""

import re

ROOM = re.compile(
    r"\b(?:room[s]?|suites?|apartment[s]?|villa[s]?|studio[s]?|bungalows?|camera|camere|doppia|tripla|"
    r"quadrupla|matrimoniale|appartament[oi]|chambres?|habitaci[oó]n(?:es)?|quartos?|apartamentos?|"
    r"(?:doppel|einzel|familien|zweibett|dreibett|mehrbett|turm|komfort|vierbett)?zimmer|kamers?|номер\w*|oda(?:lar)?|deluxe|superior|classic|standard|junior)\b|客室|房间|객실",
    re.I,
)


BOOK = re.compile(
    r"\b(?:book(?:ing)?|reserv\w*|check (?:online|availability)|prenot\w*|r[eé]serv\w*|buchen|boka|rezerv\w*)\b|预订|予約",
    re.I,
)


SERVICE = re.compile(
    r"\b(?:spa|wellness|restaurant[s]?|dining|breakfast|bar|gym|fitness|pool|swimming pool|sauna|"
    r"ristorante|piscina|benessere|colazione|centro benessere|relax area|terrazza|bistrot|"
    r"restaurante|piscine|petit d[eé]jeuner|desayuno|schwimmbad|frühstück|terrace|hammam)\b|温泉|レストラン",
    re.I,
)


AMENITY = re.compile(
    r"wi-?fi|air conditioning|aria condizionata|climatisation|aire acondicionado|mini[- ]?bar|"
    r"hairdryer|asciugacapelli|parking|parcheggio|flat[- ]screen TV|LCD screen TV|sauna|"
    r"private bathroom|bagno privato|swimming pool|piscina|breakfast|colazione|fitness cent(?:er|re)|"
    r"\b(?:WLAN|Klimaanlage|Frühstück|Parkplatz|Parkplätze|Haartrockner|Föhn|Aufzug|"
    r"desayuno|aparcamiento|gimnasio|secador de pelo|baño privado|ascensor|"
    r"petit.déjeuner|sèche.cheveux|salle de bains privative|ascenseur|piscine|fitnessraum)\b",
    re.I,
)


HEADING = 'h1,h2,h3,h4,h5,h6,[itemprop="name"],.post_title_box a,a.title,.room-title,.room-name,.card-title,.card-room__link,.w-pricing-item-title,.heading > p:first-child > strong'


NOT_ROOM = re.compile(
    r"\b(?:steam room|room equipment|room overview|dining room|function rooms?|club room for events|"
    r"seminar|banquet|wedding|getting married|restaurant|menu|meeting|conference|event|spa packages?|"
    r"restauration en chambre|service en chambre|room service|desayuno en la habitaci[oó]n|"
    r"see rooms|in all rooms|all rooms have|rooms available|rooms (?:and|&) availability|rooms on \d|hotel rooms in|"
    r"rooms (?:to|for every|for quality|with balconies)|rooms and apartments|"
    r"hotel & rooms|superior hotel|hotel in|jedes zimmer|tarifa \d+ horas|"
    r"lounge bar|timeless|cozy rooms|the club room|a room\. time|rooms, suites|wellness packages?)\b"
    r"|^\d+ (?:unique|rooms)|^rooms? & suites? |^comfortable rooms,|^room for two —",
    re.I,
)


HOTELS = {
    "hotel",
    "lodgingbusiness",
    "resort",
    "bedandbreakfast",
    "hostel",
    "motel",
    "campground",
}
