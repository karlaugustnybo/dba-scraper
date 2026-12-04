# dba-scraper

Et lille script, der bygger og vedligeholder en lokal SQLite-database med annoncer fra de DBA-kategorier, du vælger, så de kan søges og sammenlignes med SQL.

Kræver kun [uv](https://docs.astral.sh/uv/). Scriptet bruger kun Pythons standardbibliotek.

## Brug

Find kategorier. Id'erne er DBA's egne og kan være på alle tre niveauer:

```sh
uv run dba.py --list             # hovedkategorier
uv run dba.py --list 0.93        # Elektronik og hvidevarer
uv run dba.py --list 1.93.3215   # Computere
```

Tilføj kategorier (de hentes helt første gang) og hold dem opdateret:

```sh
uv run dba.py --cat 2.93.3215.43 --cat 2.93.3215.8368   # bærbare og computerdele
uv run dba.py                    # hurtig opdatering: kun nye annoncer siden sidst
uv run dba.py --full             # fx ugentligt: hent alt, opdatér priser, markér solgte
uv run dba.py --help             # alle valgmuligheder
```

Begge kørsler henter bagefter beskrivelser fra annoncesiderne, så en afbrudt kørsel kan bare startes igen. Beskrivelser koster én request pr. annonce. De kan slås fra for en kategori:

```sh
sqlite3 dba.sqlite "UPDATE categories SET descriptions = 0 WHERE id = '2.93.3905.63'"
```

## Eksempel

```sh
sqlite3 dba.sqlite "
  SELECT price, title, url FROM ads
  WHERE removed_at IS NULL AND title LIKE '%4070%'
  ORDER BY price LIMIT 20"
```

Tabellerne er beskrevet i `SCHEMA` i [dba.py](dba.py). `removed_at` sættes af `--full`, når en annonce er forsvundet fra DBA, så databasen også kan bruges til at se, hvad ting cirka blev solgt for.

## Forbehold

- Scriptet bruger den udokumenterede JSON-søgning bag dba.dk's søgeside og annoncesidernes schema.org-data. Begge dele kan ændre sig uden varsel.
- DBA viser højst ca. 2.500 resultater pr. søgning. Store kategorier deles op i landsdele og derefter i prisintervaller op til 200.000 kr. Annoncer uden pris eller over den grænse kan derfor mangle i meget store kategorier.
- Det er tænkt til personligt brug i et roligt tempo. Annoncerne er DBA's og sælgernes indhold og kan indeholde personoplysninger. Del ikke databasen.

## Licens

MIT
