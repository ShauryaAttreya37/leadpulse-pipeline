"""Texas markets: which counties a brokerage can sit in, and which cities its signals come from."""
from dataclasses import dataclass
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class Metro:
    name: str
    place: str        # used mid-sentence: "the Dallas area had 80 last week"
    adjective: str    # used in subjects: "new Dallas-area locations"
    counties: Tuple[str, ...]
    cities: Tuple[str, ...]


METROS: List[Metro] = [
    Metro("Dallas", "the Dallas area", "Dallas-area",
          ("DALLAS", "COLLIN", "DENTON", "ROCKWALL", "ELLIS", "KAUFMAN"),
          ("Dallas", "Plano", "Frisco", "McKinney", "Irving", "Richardson", "Garland", "Carrollton", "Denton",
           "Allen", "Lewisville", "Addison", "Rockwall", "Mesquite")),
    Metro("Fort Worth", "the Fort Worth area", "Fort Worth-area",
          ("TARRANT", "JOHNSON", "PARKER"),
          ("Fort Worth", "Arlington", "Grapevine", "Southlake", "Keller", "Mansfield", "Burleson", "Weatherford")),
    Metro("Houston", "the Houston area", "Houston-area",
          ("HARRIS", "FORT BEND", "MONTGOMERY", "BRAZORIA", "GALVESTON"),
          ("Houston", "Katy", "Sugar Land", "The Woodlands", "Spring", "Pearland", "Conroe", "Cypress", "Humble",
           "League City", "Richmond", "Missouri City", "Friendswood", "Galveston")),
    Metro("Austin", "the Austin area", "Austin-area",
          ("TRAVIS", "WILLIAMSON", "HAYS", "BASTROP"),
          ("Austin", "Round Rock", "Cedar Park", "Georgetown", "Pflugerville", "San Marcos", "Leander", "Kyle",
           "Buda", "Lakeway")),
    Metro("San Antonio", "the San Antonio area", "San Antonio-area",
          ("BEXAR", "COMAL", "GUADALUPE"),
          ("San Antonio", "New Braunfels", "Seguin", "Schertz", "Converse", "Live Oak")),
    Metro("El Paso", "El Paso", "El Paso", ("EL PASO",), ("El Paso", "Horizon City", "Socorro")),
    Metro("Rio Grande Valley", "the Rio Grande Valley", "Rio Grande Valley", ("HIDALGO", "CAMERON"),
          ("McAllen", "Edinburg", "Mission", "Pharr", "Weslaco", "Brownsville", "Harlingen")),
    Metro("Corpus Christi", "Corpus Christi", "Corpus Christi", ("NUECES", "SAN PATRICIO"), ("Corpus Christi", "Portland")),
    Metro("Midland-Odessa", "Midland and Odessa", "Midland-Odessa", ("MIDLAND", "ECTOR"), ("Midland", "Odessa")),
    Metro("Lubbock", "Lubbock", "Lubbock", ("LUBBOCK",), ("Lubbock",)),
    Metro("Amarillo", "Amarillo", "Amarillo", ("POTTER", "RANDALL"), ("Amarillo", "Canyon")),
    Metro("Tyler-Longview", "Tyler and Longview", "East Texas", ("SMITH", "GREGG"), ("Tyler", "Longview")),
    Metro("Killeen-Temple", "Killeen and Temple", "Killeen-Temple", ("BELL", "CORYELL"),
          ("Killeen", "Temple", "Belton", "Harker Heights", "Copperas Cove")),
    Metro("Waco", "Waco", "Waco", ("MCLENNAN",), ("Waco", "Hewitt", "Woodway")),
    Metro("Bryan-College Station", "Bryan and College Station", "Bryan-College Station", ("BRAZOS",),
          ("Bryan", "College Station")),
    Metro("Laredo", "Laredo", "Laredo", ("WEBB",), ("Laredo",)),
    Metro("Beaumont", "Beaumont and Port Arthur", "Golden Triangle", ("JEFFERSON", "ORANGE"),
          ("Beaumont", "Port Arthur", "Orange", "Nederland")),
    Metro("Abilene", "Abilene", "Abilene", ("TAYLOR",), ("Abilene",)),
    Metro("Wichita Falls", "Wichita Falls", "Wichita Falls", ("WICHITA",), ("Wichita Falls",)),
    Metro("San Angelo", "San Angelo", "San Angelo", ("TOM GREEN",), ("San Angelo",)),
]
METRO_BY_NAME: Dict[str, Metro] = {m.name: m for m in METROS}
ALL_CITY_NAMES: Tuple[str, ...] = tuple(sorted({c.lower() for m in METROS for c in m.cities}))
