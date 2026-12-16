# Nagielbaum Gym

Samodzielnie hostowana aplikacja webowa, która zamienia filmiki z ćwiczeniami (np. z Instagrama) w plany treningowe. Wklejasz link, aplikacja pobiera film i trzyma jego własną kopię, a Ty rozpisujesz, co dokładnie ćwiczyć. Podczas treningu nie musisz otwierać Instagrama.

## Funkcje

- **Serie:** seria to zestaw ćwiczeń na jakiś temat (np. „ćwiczenia na ból kolana”) i może zawierać wiele filmów. Serię zaczniesz od wgranego pliku, linku (pobieranie robi `yt-dlp`: Instagram, YouTube i inne obsługiwane serwisy) albo bez filmu, a kolejne filmy dokładasz w edytorze.
- **Ćwiczenia w serii:** każde ma nazwę oraz liczbę powtórzeń albo serie × sekundy. Wskazujesz, z którego filmu serii pochodzi (albo żadnego) i jaki jego fragment zapętla się podczas ćwiczenia.
- **Tryb treningu:** pełny ekran, duży licznik powtórzeń, odliczanie dla ćwiczeń na czas z sygnałem, postęp w stylu 5/7.
- **Historia:** oznaczasz trening jako wykonany i widzisz statystyki częstotliwości (tygodnie, ranking serii).
- **Partie ciała:** oznaczasz serie na klikalnej sylwetce i filtrujesz bibliotekę.
- **Konta:** każdy użytkownik ma własną, prywatną bibliotekę i historię. Konta tworzy administrator.

## Uruchomienie

Wymagane: Docker z Docker Compose.

```bash
git clone https://github.com/cieku/nagielbaum-gym.git
cd nagielbaum-gym
mkdir data          # tu trafią baza i filmy (musi należeć do użytkownika 1000)
docker compose up -d --build
```

Aplikacja działa pod `http://localhost:8083`. Przy pierwszym wejściu utworzysz konto administratora, więc zrób to od razu. Kolejne konta dodajesz w oknie „Konto".

Katalog danych zmienisz zmienną `DATA_PATH` (np. plik `.env` z linią `DATA_PATH=/srv/gym`). Limit wgrywanego pliku (domyślnie 500 MB) i kompresję filmów (domyślnie krótszy bok do 720 px, CRF 28) ustawisz zmiennymi `MAX_UPLOAD_MB`, `VIDEO_MAX_SIDE`, `VIDEO_CRF` i `AUDIO_KBPS` w `docker-compose.yml`. Wgrane filmy są zawsze kompresowane, a filmy z linków tylko wtedy, gdy są większe niż limit albo nie mają kodeka H.264.

## Uwagi

- **Aktualizacje `yt-dlp`:** serwisy zmieniają zabezpieczenia i wtedy pobieranie przestaje działać. Przebuduj obraz: `docker compose build --no-cache && docker compose up -d`.
- **Instagram:** czasem wymaga logowania. Wrzuć plik `cookies.txt` (format Netscape) do katalogu danych, a aplikacja go użyje. Nie udostępniaj tego pliku.
- **Bezpieczeństwo:** ciasteczko sesji nie ma flagi „secure", bo aplikacja domyślnie działa po HTTP. Jeśli wystawiasz ją poza sieć domową, postaw ją za HTTPS (np. reverse proxy lub Tailscale). Pobieranie z linków przyjmuje dowolny adres obsługiwany przez `yt-dlp`, więc konta dawaj tylko zaufanym osobom.
- **Prawo:** aplikacja jest przeznaczona do prywatnego użytku. Pobieraj wyłącznie materiały, do których masz prawo, i przestrzegaj regulaminów serwisów.

## Technologia

FastAPI, SQLite, `yt-dlp`, ffmpeg i czysty JavaScript bez bibliotek zewnętrznych w przeglądarce.
