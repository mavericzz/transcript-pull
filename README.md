# YouTube Transcript Extractor

A Flask-based web application for extracting YouTube video and channel transcripts. Features include Tor proxy support to avoid IP bans, batch transcript downloading, and eBook generation from transcripts.

## Features

- **Single Video Transcript** - Extract transcripts from individual YouTube videos
- **Channel Crawling** - Extract transcripts from all videos in a YouTube channel
- **Tor Proxy Support** - Uses Tor to avoid IP bans during batch operations
- **SRT Export** - Download transcripts as `.srt` subtitle files
- **Batch Downloads** - Download all channel transcripts as a ZIP file
- **eBook Generation** - Convert transcripts into PDF/EPUB eBooks (requires ZHIPU_API_KEY)

## Prerequisites

- Python 3.10+
- Tor proxy running on port 9050 (optional, for rate-limit avoidance)
- Google Chrome (for cookie-based YouTube access, optional)

## Installation

### 1. Clone the Repository

```bash
git clone <your-repo-url>
cd youtube-transcript
```

### 2. Create Virtual Environment

```bash
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

### 4. Run the Server

```bash
python server.py
```

The application will be available at **http://localhost:5055**

## Configuration

### Tor Proxy (Optional)

For batch channel crawling, run Tor on port 9050:

```bash
# macOS (using Homebrew)
brew install tor
tor

# Linux
sudo apt install tor
sudo systemctl start tor
```

The app works without Tor but may hit rate limits on large channel crawls.

### eBook Generation (Optional)

Set your Zhipu API key to enable eBook generation:

```bash
export ZHIPU_API_KEY=your_api_key_here
```

### Chrome Cookies (Optional)

For better success rates, you can copy Chrome cookies for YouTube:

```bash
# On macOS, Chrome cookies are typically at:
~/Library/Application Support/Google/Chrome/Default/Cookies
```

The app will attempt to use Chrome cookies automatically when available.

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Web interface |
| `/health` | GET | Health check |
| `/transcript?url=URL&lang=en` | GET | Get single video transcript |
| `/languages?url=URL` | GET | List available transcript languages |
| `/channel/videos?url=URL` | GET | List channel videos |
| `/channel/transcripts` | GET | Stream channel transcripts (SSE) |
| `/channel/download` | GET | Download all transcripts as ZIP |
| `/ebook/status` | GET | Check if eBook generation is available |
| `/ebook/generate` | POST | Generate eBook from transcripts |
| `/ebook/progress/<job_id>` | GET | Poll eBook generation progress |
| `/ebook/download/<file_id>` | GET | Download generated eBook |

## Usage

### Web Interface

1. Open http://localhost:5055
2. Paste a YouTube URL
3. Select language and action

### Command Line Examples

```bash
# Get transcript for a video
curl "http://localhost:5055/transcript?url=https://youtube.com/watch?v=VIDEO_ID&lang=en"

# List available languages
curl "http://localhost:5055/languages?url=https://youtube.com/watch?v=VIDEO_ID"

# List channel videos
curl "http://localhost:5055/channel/videos?url=https://youtube.com/@CHANNEL_HANDLE"

# Download channel transcripts as ZIP
curl -J "http://localhost:5055/channel/download?url=https://youtube.com/@CHANNEL_HANDLE&lang=en"
```

## Project Structure

```
youtube-transcript/
├── server.py          # Flask backend
├── index.html         # Web interface
├── ebook_generator.py # eBook generation module
├── requirements.txt   # Python dependencies
├── jspdf.umd.min.js   # PDF generation (client-side)
└── jszip.min.js       # ZIP creation (client-side)
```

## Troubleshooting

### "Connection reset" or "429" errors

Enable Tor proxy. The app will automatically route through Tor for channel crawls.

### No transcripts found

- Video might have transcripts disabled
- Try a different language code
- Ensure YouTube is accessible in your region

### eBook generation fails

Verify `ZHIPU_API_KEY` is set correctly in your environment.

## License

MIT License