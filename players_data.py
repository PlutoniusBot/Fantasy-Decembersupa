"""Authoritative player pool for Fantasy December.

Each row is power|name|position|holiday. This is the source of truth for
new leagues and existing-league refreshes.
"""

PLAYER_ROWS = """
6|Dreidel|Alpha|Hanukkah
6|Santa Claus|Alpha|Christmas
5|Mkeka (Straw Mat)|Alpha|Kwanzaa
5|Mrs. Claus|Alpha|Christmas
5|New Year's Glasses|Alpha|New Years
5|New York Ball (Times Square)|Alpha|New Years
6|Rudolph (Reindeer)|Alpha|Christmas
5|Shamash (Helper Candle)|Alpha|Hanukkah
5|Unity Cup (Kikombe cha Umoja)|Alpha|Kwanzaa
5|Blitzen (Reindeer)|Alpha|Christmas
5|Comet (Reindeer)|Alpha|Christmas
4|Blue Ear of Corn (Muhindi)|Tradition|Kwanzaa
4|Calico Ear of Corn (Muhindi)|Tradition|Kwanzaa
4|Golden Ear of Corn (Muhindi)|Tradition|Kwanzaa
4|Large Gold Coin 1|Tradition|Hanukkah
4|Large Gold Coin 10|Tradition|Hanukkah
4|Large Gold Coin 2|Tradition|Hanukkah
4|Large Gold Coin 3|Tradition|Hanukkah
4|Large Gold Coin 4|Tradition|Hanukkah
4|Large Gold Coin 5|Tradition|Hanukkah
4|Large Gold Coin 6|Tradition|Hanukkah
4|Large Gold Coin 7|Tradition|Hanukkah
4|Large Gold Coin 8|Tradition|Hanukkah
4|Large Gold Coin 9|Tradition|Hanukkah
4|Medium Emerald Firework|Tradition|New Years
4|Medium Gold Firework|Tradition|New Years
4|Medium Hot Pink Firework|Tradition|New Years
4|Medium Lime Green Firework|Tradition|New Years
4|Medium Magenta Firework|Tradition|New Years
4|Medium Orange Firework|Tradition|New Years
4|Medium Purple Firework|Tradition|New Years
4|Medium Red Firework|Tradition|New Years
4|Medium Royal Blue Firework|Tradition|New Years
4|Medium Silver Firework|Tradition|New Years
4|Medium Sky Blue Firework|Tradition|New Years
4|Medium Turquoise Firework|Tradition|New Years
4|Medium White Firework|Tradition|New Years
4|Medium Yellow Firework|Tradition|New Years
4|Red Ear of Corn (Muhindi)|Tradition|Kwanzaa
4|Resolution: Go to the gym|Tradition|New Years
4|Resolution: Learn guitar|Tradition|New Years
4|Resolution: Read 50 books|Tradition|New Years
4|Resolution: Run a 5K|Tradition|New Years
4|Resolution: Save more money|Tradition|New Years
4|White Ear of Corn (Muhindi)|Tradition|Kwanzaa
4|Zawadi (Gift) 1|Tradition|Kwanzaa
4|Zawadi (Gift) 10|Tradition|Kwanzaa
4|Zawadi (Gift) 2|Tradition|Kwanzaa
4|Zawadi (Gift) 3|Tradition|Kwanzaa
4|Zawadi (Gift) 4|Tradition|Kwanzaa
4|Zawadi (Gift) 5|Tradition|Kwanzaa
4|Zawadi (Gift) 6|Tradition|Kwanzaa
4|Zawadi (Gift) 7|Tradition|Kwanzaa
4|Zawadi (Gift) 8|Tradition|Kwanzaa
4|Zawadi (Gift) 9|Tradition|Kwanzaa
3|Aurora (Reindeer)|Prospect|Christmas
3|Biscuit (Reindeer)|Prospect|Christmas
3|Dog (Zodiac)|Prospect|New Years
3|Dragon (Zodiac)|Prospect|New Years
3|Elephant 1|Prospect|Hanukkah
3|Elephant 2|Prospect|Hanukkah
3|Elephant 3|Prospect|Hanukkah
3|Elephant 4|Prospect|Hanukkah
3|Elephant 5|Prospect|Hanukkah
3|Frost (Reindeer)|Prospect|Christmas
3|Goat (Zodiac)|Prospect|New Years
3|Hazel (Reindeer)|Prospect|Christmas
3|Horse (Zodiac)|Prospect|New Years
3|Juniper (Reindeer)|Prospect|Christmas
3|Lion 1|Prospect|Hanukkah
3|Lion 2|Prospect|Hanukkah
3|Lion 3|Prospect|Hanukkah
3|Lion 4|Prospect|Hanukkah
3|Lion 5|Prospect|Hanukkah
3|Marigold (Reindeer)|Prospect|Christmas
3|Misty (Reindeer)|Prospect|Christmas
3|Monkey (Zodiac)|Prospect|New Years
3|Orion (Reindeer)|Prospect|Christmas
3|Ox (Zodiac)|Prospect|New Years
3|Pig (Zodiac)|Prospect|New Years
3|Pixel (Reindeer)|Prospect|Christmas
3|Rabbit (Zodiac)|Prospect|New Years
3|Rat (Zodiac)|Prospect|New Years
3|Rooster (Zodiac)|Prospect|New Years
3|Snake (Zodiac)|Prospect|New Years
3|Sprinter (Reindeer)|Prospect|Christmas
3|Tiger (Zodiac)|Prospect|New Years
3|Willow (Reindeer)|Prospect|Christmas
3|Ziggy (Reindeer)|Prospect|Christmas
3|Annabelle (Reindeer)|Support|Christmas
3|Arrow (Reindeer)|Support|Christmas
3|Black Candle: Umoja|Support|Kwanzaa
3|Chet (Reindeer)|Support|Christmas
3|Clarice (Reindeer)|Support|Christmas
4|Cupid (Reindeer)|Support|Christmas
3|Dancer (Reindeer)|Support|Christmas
4|Dasher (Reindeer)|Support|Christmas
4|Donner (Reindeer)|Support|Christmas
3|Fireball (Reindeer)|Support|Christmas
3|Green Candle: Imani|Support|Kwanzaa
3|Green Candle: Nia|Support|Kwanzaa
3|Green Candle: Ujima|Support|Kwanzaa
3|Large Emerald Firework|Support|New Years
3|Large Gold Firework|Support|New Years
3|Large Hot Pink Firework|Support|New Years
3|Large Lime Green Firework|Support|New Years
3|Large Magenta Firework|Support|New Years
3|Large Orange Firework|Support|New Years
3|Large Purple Firework|Support|New Years
3|Large Red Firework|Support|New Years
3|Large Royal Blue Firework|Support|New Years
3|Large Silver Firework|Support|New Years
3|Large Sky Blue Firework|Support|New Years
3|Large Turquoise Firework|Support|New Years
3|Large White Firework|Support|New Years
3|Large Yellow Firework|Support|New Years
3|Menorah Branch 1 (Candle 1)|Support|Hanukkah
3|Menorah Branch 2 (Candle 2)|Support|Hanukkah
3|Menorah Branch 3 (Candle 3)|Support|Hanukkah
3|Menorah Branch 4 (Candle 4)|Support|Hanukkah
3|Menorah Branch 5 (Candle 5)|Support|Hanukkah
3|Menorah Branch 6 (Candle 6)|Support|Hanukkah
3|Menorah Branch 7 (Candle 7)|Support|Hanukkah
3|Menorah Branch 8 (Candle 8)|Support|Hanukkah
3|Niko (Reindeer)|Support|Christmas
3|Olive (Reindeer)|Support|Christmas
3|Prancer (Reindeer)|Support|Christmas
3|Red Candle: Kujichagulia|Support|Kwanzaa
3|Red Candle: Kuumba|Support|Kwanzaa
3|Red Candle: Ujamaa|Support|Kwanzaa
3|Robbie (Reindeer)|Support|Christmas
3|Sven (Reindeer)|Support|Christmas
3|Vixen (Reindeer)|Support|Christmas
3|Zoey (Reindeer)|Support|Christmas
2|Ancestor Amara|Worker|Kwanzaa
2|Ancestor Sekou|Worker|Kwanzaa
2|Buttons Tinkerbolt (Elf)|Worker|Christmas
2|Cinnamon Sleighbell (Elf)|Worker|Christmas
2|Medium Gold Coin 1|Worker|Hanukkah
2|Medium Gold Coin 10|Worker|Hanukkah
2|Medium Gold Coin 4|Worker|Hanukkah
2|Medium Gold Coin 7|Worker|Hanukkah
2|Medium Gold Coin 9|Worker|Hanukkah
2|Mistletoe Stockingstuffer (Elf)|Worker|Christmas
2|Small Purple Firework|Worker|New Years
2|Small Royal Blue Firework|Worker|New Years
1|Ancestor Abena|Worker|Kwanzaa
1|Ancestor Chike|Worker|Kwanzaa
1|Ancestor Dalila|Worker|Kwanzaa
1|Ancestor Emeka|Worker|Kwanzaa
1|Ancestor Folami|Worker|Kwanzaa
1|Ancestor Gyasi|Worker|Kwanzaa
1|Ancestor Habiba|Worker|Kwanzaa
1|Ancestor Idris|Worker|Kwanzaa
1|Ancestor Jabari|Worker|Kwanzaa
1|Ancestor Jelani|Worker|Kwanzaa
1|Ancestor Kamaria|Worker|Kwanzaa
1|Ancestor Kwame|Worker|Kwanzaa
1|Ancestor Makena|Worker|Kwanzaa
1|Ancestor Mosi|Worker|Kwanzaa
1|Ancestor Nia|Worker|Kwanzaa
1|Ancestor Nuru|Worker|Kwanzaa
1|Ancestor Tau|Worker|Kwanzaa
1|Ancestor Zuri|Worker|Kwanzaa
1|Bubbles Candycane (Elf)|Worker|Christmas
1|Buttons Snowpatch (Elf)|Worker|Christmas
1|Cinnamon Candycane (Elf)|Worker|Christmas
1|Cinnamon Sparklefoot (Elf)|Worker|Christmas
1|Cinnamon Stockingstuffer (Elf)|Worker|Christmas
1|Cocoa Candycane (Elf)|Worker|Christmas
1|Cocoa Stockingstuffer (Elf)|Worker|Christmas
1|Fizz Bellwhistle (Elf)|Worker|Christmas
1|Gingersnap Merrymitten (Elf)|Worker|Christmas
1|Gingersnap Snowpatch (Elf)|Worker|Christmas
1|Jingle Frostytoes (Elf)|Worker|Christmas
1|Jingle Sparklefoot (Elf)|Worker|Christmas
1|Medium Gold Coin 2|Worker|Hanukkah
1|Medium Gold Coin 3|Worker|Hanukkah
1|Medium Gold Coin 5|Worker|Hanukkah
1|Medium Gold Coin 6|Worker|Hanukkah
1|Medium Gold Coin 8|Worker|Hanukkah
1|Mistletoe Bellwhistle (Elf)|Worker|Christmas
1|Nutmeg Bellwhistle (Elf)|Worker|Christmas
1|Nutmeg Gumdrop (Elf)|Worker|Christmas
1|Pepper Merrymitten (Elf)|Worker|Christmas
1|Pepper Snowpatch (Elf)|Worker|Christmas
1|Pepper Sparklefoot (Elf)|Worker|Christmas
1|Pepper Tinkerbolt (Elf)|Worker|Christmas
1|Small Emerald Firework|Worker|New Years
1|Small Gold Coin 1|Worker|Hanukkah
1|Small Gold Coin 10|Worker|Hanukkah
1|Small Gold Coin 11|Worker|Hanukkah
1|Small Gold Coin 12|Worker|Hanukkah
1|Small Gold Coin 13|Worker|Hanukkah
1|Small Gold Coin 14|Worker|Hanukkah
1|Small Gold Coin 15|Worker|Hanukkah
1|Small Gold Coin 16|Worker|Hanukkah
1|Small Gold Coin 17|Worker|Hanukkah
1|Small Gold Coin 18|Worker|Hanukkah
1|Small Gold Coin 19|Worker|Hanukkah
1|Small Gold Coin 2|Worker|Hanukkah
1|Small Gold Coin 20|Worker|Hanukkah
1|Small Gold Coin 3|Worker|Hanukkah
1|Small Gold Coin 4|Worker|Hanukkah
1|Small Gold Coin 5|Worker|Hanukkah
1|Small Gold Coin 6|Worker|Hanukkah
1|Small Gold Coin 7|Worker|Hanukkah
1|Small Gold Coin 8|Worker|Hanukkah
1|Small Gold Coin 9|Worker|Hanukkah
1|Small Gold Firework|Worker|New Years
1|Small Hot Pink Firework|Worker|New Years
1|Small Lime Green Firework|Worker|New Years
1|Small Magenta Firework|Worker|New Years
1|Small Orange Firework|Worker|New Years
1|Small Red Firework|Worker|New Years
1|Small Silver Firework|Worker|New Years
1|Small Sky Blue Firework|Worker|New Years
1|Small Turquoise Firework|Worker|New Years
1|Small White Firework|Worker|New Years
1|Small Yellow Firework|Worker|New Years
1|Snowball Bellwhistle (Elf)|Worker|Christmas
1|Snowball Sparklefoot (Elf)|Worker|Christmas
1|Sprinkle Sparklefoot (Elf)|Worker|Christmas
1|Sugarplum Frostytoes (Elf)|Worker|Christmas
1|Sugarplum Snowpatch (Elf)|Worker|Christmas
1|Wobble Frostytoes (Elf)|Worker|Christmas
1|Wobble Sparklefoot (Elf)|Worker|Christmas
"""

POSITIONS = ["Alpha", "Support", "Worker", "Prospect", "Tradition"]


def all_players():
    """Yield (holiday, player name, position, starting power) rows."""
    for row in PLAYER_ROWS.strip().splitlines():
        power, name, position, holiday = row.split("|", 3)
        yield holiday, name, position, int(power)
