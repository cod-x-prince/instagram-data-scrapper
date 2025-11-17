import os
import subprocess
from datetime import datetime
import time
import instaloader
from instaloader.exceptions import TwoFactorAuthRequiredException, BadCredentialsException, ConnectionException
import google.generativeai as genai
from google.api_core import exceptions
from dotenv import load_dotenv
import logging
import colorlog
import yt_dlp
import requests
import json
from urllib.parse import urlparse
import pymongo
from bson import ObjectId
from concurrent.futures import ThreadPoolExecutor, as_completed

# --- CONFIGURATION ---
load_dotenv()
INSTA_USERNAME = os.getenv("INSTA_USERNAME")
INSTA_PASSWORD = os.getenv("INSTA_PASSWORD")
GEMINI_API_KEY = os.getenv("GOOGLE_API_KEY")
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017/")

TARGET_USERNAME = "purab_darda"
OUTPUT_DIR = "insta_analysis"
LOG_FILE = os.path.join(OUTPUT_DIR, "insta_analysis.log")
DELAY_BETWEEN_VIDEOS = 5  # Reduced delay since we're processing in parallel
RETRY_DELAY = 60
MAX_RETRIES = 3
DB_NAME = "instagram_analysis"
COLLECTION_NAME = f"user_{TARGET_USERNAME}"
MAX_WORKERS = 4  # Number of parallel threads - adjust based on your system and API limits

# --- LOGGING SETUP ---
os.makedirs(OUTPUT_DIR, exist_ok=True)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = colorlog.StreamHandler()
    handler.setFormatter(colorlog.ColoredFormatter(
        '%(log_color)s%(levelname)-8s%(reset)s %(message)s', 
        log_colors={
            'DEBUG': 'cyan', 
            'INFO': 'green', 
            'WARNING': 'yellow', 
            'ERROR': 'red', 
            'CRITICAL': 'red,bg_white'
        }
    ))
    logger.addHandler(handler)
    file_handler = logging.FileHandler(LOG_FILE, mode='w')
    file_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(file_handler)

# --- VALIDATE .env variables ---
if not all([INSTA_USERNAME, INSTA_PASSWORD, GEMINI_API_KEY]):
    logger.critical("Ensure INSTA_USERNAME, INSTA_PASSWORD, and GOOGLE_API_KEY are in your .env file.")
    exit()

# --- MONGODB SETUP ---
class MongoDBManager:
    def __init__(self, uri, db_name, collection_name):
        try:
            self.client = pymongo.MongoClient(uri)
            self.db = self.client[db_name]
            self.collection = self.db[collection_name]
            # Create indexes for better performance
            self.collection.create_index("shortcode", unique=True)
            self.collection.create_index("processing_date")
            logger.info(f"Connected to MongoDB: {db_name}.{collection_name}")
        except Exception as e:
            logger.error(f"Failed to connect to MongoDB: {str(e)}")
            raise

    def post_exists(self, shortcode):
        """Check if a post already exists in the database"""
        return self.collection.count_documents({"shortcode": shortcode}) > 0

    def insert_post(self, post_data):
        """Insert a new post into the database"""
        try:
            result = self.collection.insert_one(post_data)
            logger.info(f"Inserted post {post_data['shortcode']} with ID: {result.inserted_id}")
            return result.inserted_id
        except pymongo.errors.DuplicateKeyError:
            logger.warning(f"Post {post_data['shortcode']} already exists in database")
            return None
        except Exception as e:
            logger.error(f"Failed to insert post: {str(e)}")
            return None

    def get_all_posts(self):
        """Retrieve all posts from the database"""
        try:
            return list(self.collection.find({}))
        except Exception as e:
            logger.error(f"Failed to retrieve posts: {str(e)}")
            return []

# Initialize MongoDB connection
try:
    db_manager = MongoDBManager(MONGO_URI, DB_NAME, COLLECTION_NAME)
except Exception as e:
    logger.error("Could not initialize MongoDB connection. Continuing without database functionality.")
    db_manager = None

# --- INITIALIZATION ---
L = instaloader.Instaloader(
    download_videos=False, 
    download_pictures=False, 
    download_video_thumbnails=False,
    download_geotags=False, 
    download_comments=False, 
    save_metadata=False, 
    compress_json=False
)

# --- Login Block with improved error handling ---
def instagram_login():
    for attempt in range(MAX_RETRIES):
        try:
            logger.info(f"Attempting to log in as {INSTA_USERNAME} (attempt {attempt + 1}/{MAX_RETRIES})...")
            L.login(INSTA_USERNAME, INSTA_PASSWORD)
            logger.info("Login successful.")
            return True
        except TwoFactorAuthRequiredException:
            logger.warning("Two-Factor Authentication is required.")
            two_factor_code = input("   Enter the 2FA code from your authenticator app or SMS: ")
            logger.info("Attempting login with 2FA code...")
            try:
                L.two_factor_login(two_factor_code)
                logger.info("2FA login successful.")
                return True
            except BadCredentialsException:
                logger.error("Invalid 2FA code. Please try again.")
                continue
        except BadCredentialsException:
            logger.error("Invalid Instagram credentials.")
            return False
        except ConnectionException:
            logger.warning(f"Connection error during login. Retrying in {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)
        except Exception as e:
            logger.error(f"Unexpected error during login: {str(e)}")
            return False
    
    logger.error("Failed to log in after multiple attempts.")
    return False

# --- Improved download function with multiple fallbacks ---
def download_video(post, output_dir):
    shortcode = post.shortcode
    post_url = f"https://www.instagram.com/p/{shortcode}/"
    video_path = os.path.join(output_dir, f"{shortcode}.mp4")
    
    # Method 1: Try yt-dlp first
    try:
        logger.info(f"[{shortcode}] Attempting download with yt-dlp")
        ydl_opts = {
            'outtmpl': os.path.join(output_dir, f'{shortcode}.%(ext)s'),
            'quiet': True,
            'merge_output_format': 'mp4',
            'no_warnings': True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([post_url])
        
        if os.path.exists(video_path):
            logger.info(f"[{shortcode}] Download successful with yt-dlp")
            return video_path
    except Exception as e:
        logger.warning(f"[{shortcode}] yt-dlp download failed: {str(e)}")
    
    # Method 2: Try direct download from instaloader
    try:
        logger.info(f"[{shortcode}] Trying direct download from instaloader...")
        L.download_post(post, target=output_dir)
        
        # Find the downloaded file
        for file in os.listdir(output_dir):
            if file.endswith(('.mp4', '.mkv', '.webm')):
                downloaded_path = os.path.join(output_dir, file)
                # Rename to consistent format
                if downloaded_path != video_path:
                    os.rename(downloaded_path, video_path)
                logger.info(f"[{shortcode}] Download successful with instaloader")
                return video_path
    except Exception as e:
        logger.warning(f"[{shortcode}] Instaloader download failed: {str(e)}")
    
    # Method 3: Try to get video URL and download with requests
    try:
        logger.info(f"[{shortcode}] Trying to get video URL and download with requests...")
        video_url = post.video_url
        if video_url:
            logger.info(f"[{shortcode}] Found video URL: {video_url}")
            response = requests.get(video_url, stream=True, timeout=30)
            if response.status_code == 200:
                with open(video_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
                logger.info(f"[{shortcode}] Download successful with direct URL")
                return video_path
    except Exception as e:
        logger.warning(f"[{shortcode}] Direct URL download failed: {str(e)}")
    
    logger.error(f"[{shortcode}] All download methods failed")
    return None

# --- REWRITTEN FUNCTION with 2-Step AI Process ---
def process_audio_with_gemini(audio_path, retries=3):
    if not os.path.exists(audio_path):
        logger.error(f"Audio file does not exist: {audio_path}")
        return "Audio file missing", "Cannot process missing audio file"
    
    # Check file size to avoid processing empty files
    if os.path.getsize(audio_path) < 1024:  # Less than 1KB
        logger.warning("Audio file is too small, likely contains no audio")
        return "No audio detected", "Audio file too small to contain speech"
    
    logger.info("Uploading audio file to Google...")
    try:
        audio_file = genai.upload_file(path=audio_path)
        while audio_file.state.name == "PROCESSING":
            logger.debug("Waiting for file processing...")
            time.sleep(2)
            audio_file = genai.get_file(audio_file.name)
        
        if audio_file.state.name == "FAILED":
            raise ValueError("Audio file processing failed on the server.")
    except Exception as e:
        logger.error(f"Failed to upload audio file: {str(e)}")
        if retries > 0:
            logger.info(f"Retrying upload in {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)
            return process_audio_with_gemini(audio_path, retries - 1)
        else:
            return "Upload failed after retries", "Cannot process audio"

    try:
        # --- API Call #1: Transcription ---
        logger.info("Step 1: Transcribing audio...")
        transcribe_prompt = ("Please provide a full and accurate transcription of all the spoken words in this audio file. "
                             "If no clear speech is detected, return only the words 'NO SPEECH DETECTED'.")
        transcription_response = gemini_model.generate_content([transcribe_prompt, audio_file])
        transcript = transcription_response.text.strip()

        # --- Check Transcript Quality ---
        if not transcript or "NO SPEECH DETECTED" in transcript.upper():
            logger.warning("No speech detected in audio or transcription failed.")
            return transcript, "No speech detected; summary not possible."

        # --- API Call #2: Summarization ---
        logger.info("Step 2: Transcription successful. Now generating summary...")
        summary_prompt = (f"You are a highly skilled analyst. Create a concise, journal-style summary of the following text. "
                          f"Focus on the key topics, the main message, and the overall tone.\n\n"
                          f"TEXT TO SUMMARIZE:\n---\n{transcript}\n---")
        summary_response = gemini_model.generate_content(summary_prompt)
        summary = summary_response.text.strip()
        
        return transcript, summary

    except exceptions.ResourceExhausted as e:
        if retries > 0:
            logger.warning(f"Rate limit hit. Waiting for {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)
            return process_audio_with_gemini(audio_path, retries - 1)
        else:
            logger.error("Rate limit hit and no retries left.", exc_info=True)
            return "Failed due to rate limit.", "Failed to generate summary."
    except Exception as e:
        logger.error("An unknown error occurred during Gemini processing.", exc_info=True)
        if retries > 0:
            logger.info(f"Retrying processing in {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)
            return process_audio_with_gemini(audio_path, retries - 1)
        else:
            return "An unknown error occurred during processing.", "Failed to generate summary."

# --- Function to extract additional post metadata ---
def extract_post_metadata(post):
    """Extract comprehensive metadata from an Instagram post"""
    return {
        "shortcode": post.shortcode,
        "url": f"https://www.instagram.com/p/{post.shortcode}/",
        "date": post.date_utc,
        "caption": post.caption if post.caption else "",
        "likes": post.likes,
        "comments": post.comments,
        "views": post.video_view_count if post.is_video else 0,
        "duration": post.video_duration if post.is_video else 0,
        "is_video": post.is_video,
        "location": post.location.name if post.location else "",
        "mentions": [user.username for user in post.tagged_users],
        "hashtags": post.caption_hashtags if post.caption else []
    }

# --- Function to save raw data to JSON file ---
def save_raw_data(entries, username):
    """Save all scraped data to a comprehensive JSON file"""
    raw_data_path = os.path.join(OUTPUT_DIR, f"{username}_raw_data.json")
    
    try:
        with open(raw_data_path, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2, default=str)
        logger.info(f"Raw data saved to: {raw_data_path}")
        return True
    except Exception as e:
        logger.error(f"Failed to save raw data: {str(e)}")
        return False

# --- Helper function for date formatting ---
def format_date_for_display(date_value):
    """Format a date value for display in the report, handling various input types"""
    if date_value is None:
        return "N/A"
    
    # If it's already a string, try to parse it
    if isinstance(date_value, str):
        try:
            # Try various date formats that might come from MongoDB or JSON
            for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%d', '%Y-%m-%dT%H:%M:%SZ'):
                try:
                    date_obj = datetime.strptime(date_value, fmt)
                    return date_obj.strftime('%Y-%m-%d')
                except ValueError:
                    continue
            # If none of the formats work, return the original string
            return date_value
        except:
            return date_value
    
    # If it's a datetime object
    if hasattr(date_value, 'strftime'):
        return date_value.strftime('%Y-%m-%d')
    
    # Fallback for any other type
    return str(date_value)

# --- Analysis helper functions ---
def analyze_content_themes(entries):
    """Analyze and categorize content themes"""
    themes = {}
    for entry in entries:
        summary = entry.get('summary', '').lower()
        
        if any(word in summary for word in ['trade', 'trading', 'stock market']):
            themes['Trading Education'] = themes.get('Trading Education', 0) + 1
        if any(word in summary for word in ['invest', 'investment', 'long-term']):
            themes['Investment Advice'] = themes.get('Investment Advice', 0) + 1
        if any(word in summary for word in ['channel', 'subscribe', 'follow']):
            themes['Content Promotion'] = themes.get('Content Promotion', 0) + 1
        if any(word in summary for word in ['beginner', 'basic', 'introduction']):
            themes['Beginner Education'] = themes.get('Beginner Education', 0) + 1
        if any(word in summary for word in ['advanced', 'strategy', 'technique']):
            themes['Advanced Strategies'] = themes.get('Advanced Strategies', 0) + 1
    
    return themes

def assess_educational_value(entries):
    """Assess the overall educational value of the content"""
    total_score = 0
    valid_entries = 0
    
    for entry in entries:
        summary = entry.get('summary', '').lower()
        transcript = entry.get('full_transcript', '').lower()
        
        # Skip entries without proper analysis
        if not summary or "failed" in summary or "no speech" in summary:
            continue
            
        # Score based on content characteristics
        score = 0
        if any(word in summary for word in ['explain', 'teach', 'educate', 'learn']):
            score += 2
        if len(transcript.split()) > 100:  # Substantial content
            score += 2
        if any(word in summary for word in ['example', 'case study', 'practical']):
            score += 2
        if not any(word in summary for word in ['subscribe', 'follow', 'promote']):
            score += 1
        if any(word in summary for word in ['concept', 'principle', 'theory']):
            score += 1
            
        total_score += min(score, 5)  # Cap at 5 per video
        valid_entries += 1
    
    return min(round(total_score / valid_entries * 2, 1), 10) if valid_entries else 0

def analyze_teaching_style(entries):
    """Analyze the teaching style used in the content"""
    style_analysis = {
        "Language": "Primarily Hindi with some English terms",
        "Complexity": "Mixed basic and intermediate concepts",
        "Engagement": "Uses direct address and calls to action",
        "Pacing": "Generally fast-paced with quick concept explanations"
    }
    
    # Refine based on actual content
    for entry in entries:
        transcript = entry.get('full_transcript', '').lower()
        
        if any(word in transcript for word in ['simple', 'basic', 'easy']):
            style_analysis["Complexity"] = "Focuses on basic concepts for beginners"
        if any(word in transcript for word in ['advanced', 'complex', 'strategy']):
            style_analysis["Complexity"] = "Includes some advanced concepts"
        if any(word in transcript for word in ['example', 'practical', 'real-world']):
            style_analysis["Teaching Method"] = "Uses practical examples"
    
    return style_analysis

def assess_video_educational_value(entry):
    """Assess the educational value of a single video"""
    summary = entry.get('summary', '').lower()
    transcript = entry.get('full_transcript', '').lower()
    
    # Check if processing failed
    if "failed" in summary or "no speech" in summary:
        return "Processing failed - could not assess educational value"
    
    positive_factors = []
    if any(word in summary for word in ['explain', 'teach', 'educate']):
        positive_factors.append("Clear educational intent")
    if len(transcript.split()) > 150:
        positive_factors.append("Substantial content depth")
    if any(word in summary for word in ['example', 'practical', 'application']):
        positive_factors.append("Practical examples provided")
    if any(word in summary for word in ['concept', 'principle', 'theory']):
        positive_factors.append("Theoretical foundation included")
    
    if not positive_factors:
        return "Limited educational value - primarily promotional content"
    
    return "High educational value: " + "; ".join(positive_factors)

def extract_learning_points(entry):
    """Extract key learning points from a video"""
    summary = entry.get('summary', '')
    learning_points = []
    
    if 'investing' in summary.lower():
        learning_points.append("Long-term investment strategies")
    if 'trading' in summary.lower():
        learning_points.append("Trading techniques and approaches")
    if 'dividend' in summary.lower():
        learning_points.append("Dividend income concepts")
    if any(word in summary.lower() for word in ['channel', 'youtube', 'resource']):
        learning_points.append("Recommended educational resources")
    
    # Add more specific points based on content
    if not learning_points and "failed" not in summary.lower() and "no speech" not in summary.lower():
        learning_points.append("General financial education concepts")
    
    return learning_points

def generate_recommendations(entries):
    """Generate recommendations for improving educational content"""
    recommendations = [
        "Consider adding more practical examples and case studies",
        "Include visual aids or diagrams to explain complex concepts",
        "Provide more structured learning pathways for beginners",
        "Balance promotional content with educational value",
        "Consider creating content series on specific topics for deeper learning"
    ]
    
    # Customize recommendations based on analysis
    educational_score = assess_educational_value(entries)
    if educational_score < 6:
        recommendations.append("Focus more on educational content rather than promotion")
    
    themes = analyze_content_themes(entries)
    if themes.get('Content Promotion', 0) > themes.get('Trading Education', 0):
        recommendations.append("Reduce promotional content and increase educational material")
    
    return recommendations

def generate_analysis_report(entries, username):
    """Generate an educational analysis report from the processed data"""
    report_path = os.path.join(OUTPUT_DIR, f"{username}_educational_analysis.md")
    
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(f"# Educational Analysis of @{username}'s Content\n\n")
            f.write(f"*Report generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*\n\n")
            
            if not entries:
                f.write("No videos were successfully processed.\n")
                return True
                
            # Filter out entries that are just metadata without analysis
            analyzed_entries = [entry for entry in entries if 'summary' in entry and 'full_transcript' in entry]
            
            # Executive Summary
            f.write("## Executive Summary\n\n")
            f.write(f"Analysis of {len(analyzed_entries)} videos from @{username} reveals:\n\n")
            
            if not analyzed_entries:
                f.write("No videos were successfully analyzed (transcription/summary failed).\n")
                return True
            
            # Content themes analysis
            themes = analyze_content_themes(analyzed_entries)
            f.write("### Content Themes Identified\n")
            for theme, count in themes.items():
                f.write(f"- {theme}: {count} video(s)\n")
            f.write("\n")
            
            # Educational value assessment
            f.write("### Educational Value Assessment\n")
            educational_score = assess_educational_value(analyzed_entries)
            f.write(f"Overall educational score: {educational_score}/10\n\n")
            
            # Teaching style analysis
            f.write("### Teaching Style Analysis\n")
            teaching_style = analyze_teaching_style(analyzed_entries)
            for aspect, description in teaching_style.items():
                f.write(f"- **{aspect}**: {description}\n")
            f.write("\n")
            
            # Individual video analyses
            f.write("## Detailed Video Analysis\n\n")
            for i, entry in enumerate(analyzed_entries, 1):
                # Handle date formatting
                display_date = format_date_for_display(entry.get('date'))
                
                f.write(f"### Video {i}: {entry['shortcode']}\n\n")
                f.write(f"**Date**: {display_date}  \n")
                f.write(f"**URL**: {entry['url']}  \n")
                f.write(f"**Likes**: {entry.get('likes', 'N/A')}  \n")
                f.write(f"**Views**: {entry.get('views', 'N/A')}  \n")
                f.write(f"**Comments**: {entry.get('comments', 'N/A')}  \n\n")
                
                f.write("#### Summary\n")
                f.write(f"{entry['summary']}\n\n")
                
                f.write("#### Educational Value\n")
                f.write(f"{assess_video_educational_value(entry)}\n\n")
                
                f.write("#### Key Learning Points\n")
                learning_points = extract_learning_points(entry)
                for point in learning_points:
                    f.write(f"- {point}\n")
                f.write("\n")
                
                # Only show transcript excerpt to keep report concise
                transcript_preview = entry.get('full_transcript', '')[:300] + "..." if len(entry.get('full_transcript', '')) > 300 else entry.get('full_transcript', '')
                f.write("#### Transcript Preview\n")
                f.write(f"{transcript_preview}\n\n")
                
                f.write("---\n\n")
            
            # Recommendations section
            f.write("## Recommendations for Educational Content Creation\n\n")
            recommendations = generate_recommendations(analyzed_entries)
            for rec in recommendations:
                f.write(f"- {rec}\n")
            f.write("\n")
            
            # Appendix with technical details
            f.write("## Appendix: Technical Details\n\n")
            f.write(f"- Analysis performed using Gemini 1.5 Pro AI model\n")
            f.write(f"- Videos processed: {len(analyzed_entries)}\n")
            f.write(f"- Total words transcribed: {sum(len(entry.get('full_transcript', '').split()) for entry in analyzed_entries)}\n")
            if db_manager:
                f.write(f"- Data stored in MongoDB: {DB_NAME}.{COLLECTION_NAME}\n")
            f.write(f"- Report generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        
        logger.info(f"Educational analysis report saved to: {report_path}")
        return True
    except Exception as e:
        logger.error(f"Failed to generate analysis report: {str(e)}")
        return False

# --- Core function to process a single post ---
def process_single_post(post):
    """Process a single Instagram post (download, transcribe, analyze)"""
    shortcode = post.shortcode
    
    # Check if post already exists in database
    if db_manager and db_manager.post_exists(shortcode):
        logger.info(f"[{shortcode}] Post already exists in database. Skipping.")
        post_metadata = extract_post_metadata(post)
        post_metadata["already_processed"] = True
        return post_metadata
    
    try:
        logger.info(f"[{shortcode}] Starting processing...")
        post_dir = os.path.join(OUTPUT_DIR, shortcode)
        os.makedirs(post_dir, exist_ok=True)
        
        # Extract metadata first
        post_metadata = extract_post_metadata(post)
        
        # Download video with multiple fallback methods
        video_path = download_video(post, post_dir)
        
        if not video_path or not os.path.exists(video_path):
            logger.error(f"[{shortcode}] Video file not found after download attempts.")
            return post_metadata

        logger.info(f"[{shortcode}] Extracting audio with ffmpeg...")
        audio_path = os.path.join(post_dir, "audio.wav")
        try:
            subprocess.run(
                ['ffmpeg', '-i', video_path, '-vn', '-acodec', 'pcm_s16le', 
                 '-ar', '16000', '-ac', '1', '-y', audio_path],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except subprocess.CalledProcessError as e:
            logger.error(f"[{shortcode}] FFmpeg failed to extract audio: {str(e)}")
            return post_metadata
            
        if not os.path.exists(audio_path):
            logger.error(f"[{shortcode}] Audio extraction failed.")
            return post_metadata
            
        transcript_text, summary = process_audio_with_gemini(audio_path)
        
        # Combine metadata with processed content
        complete_entry = {
            **post_metadata,
            "summary": summary,
            "full_transcript": transcript_text,
            "processing_date": datetime.now(),
            "already_processed": False
        }
        
        # Save to MongoDB if available
        if db_manager:
            db_manager.insert_post(complete_entry)
            
        logger.info(f"[{shortcode}] Successfully processed and saved.")
        return complete_entry
        
    except Exception as e:
        logger.error(f"[{shortcode}] An error occurred during processing: {str(e)}")
        # Return at least the metadata if we have it
        return post_metadata if 'post_metadata' in locals() else {"shortcode": shortcode, "error": str(e)}
    finally:
        # Clean up large files to save space
        try:
            if 'video_path' in locals() and video_path and os.path.exists(video_path):
                os.remove(video_path)
            if 'audio_path' in locals() and audio_path and os.path.exists(audio_path):
                os.remove(audio_path)
        except Exception as e:
            logger.warning(f"[{shortcode}] Could not clean up files: {str(e)}")

# --- MAIN PROCESSING LOOP ---
def main():
    # Configure Gemini API
    try:
        genai.configure(api_key=GEMINI_API_KEY)
        global gemini_model
        gemini_model = genai.GenerativeModel('models/gemini-1.5-pro-latest')
    except Exception as e:
        logger.error("Error configuring Google AI client.", exc_info=True)
        return
    
    # Login to Instagram
    if not instagram_login():
        return
    
    post_login_delay = 10
    logger.info(f"Pausing for {post_login_delay} seconds to appear more human...")
    time.sleep(post_login_delay)
    
    # Get profile and all video posts
    logger.info(f"Starting analysis for Instagram user: {TARGET_USERNAME}")
    try:
        profile = instaloader.Profile.from_username(L.context, TARGET_USERNAME)
    except Exception as e:
        logger.error(f"Error fetching profile for {TARGET_USERNAME}.", exc_info=True)
        return
    
    try:
        video_posts = [p for p in profile.get_posts() if p.is_video]
        logger.info(f"Found {len(video_posts)} video posts for user {TARGET_USERNAME}")
    except Exception as e:
        logger.error(f"Error fetching posts for {TARGET_USERNAME}.", exc_info=True)
        return
        
    if not video_posts:
        logger.warning(f"No video posts found for user {TARGET_USERNAME}.")
        return
        
    # Process posts in parallel using ThreadPoolExecutor
    all_entries = []
    processed_count = 0
    skipped_count = 0
    failed_count = 0
    
    logger.info(f"Starting parallel processing with {MAX_WORKERS} workers...")
    
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        # Submit all posts for processing
        future_to_post = {executor.submit(process_single_post, post): post for post in video_posts}
        
        # Process results as they complete
        for future in as_completed(future_to_post):
            post = future_to_post[future]
            try:
                result = future.result()
                all_entries.append(result)
                
                if result.get("already_processed", False):
                    skipped_count += 1
                elif "error" in result:
                    failed_count += 1
                else:
                    processed_count += 1
                    
            except Exception as e:
                logger.error(f"Error processing post {post.shortcode}: {str(e)}")
                failed_count += 1
                all_entries.append({"shortcode": post.shortcode, "error": str(e)})
    
    # If we have a database, try to get any previously processed posts
    if db_manager:
        try:
            db_posts = db_manager.get_all_posts()
            # Add any posts that weren't processed in this session
            for db_post in db_posts:
                if not any(entry.get('shortcode') == db_post.get('shortcode') for entry in all_entries):
                    # Convert ObjectId to string for JSON serialization
                    if '_id' in db_post and isinstance(db_post['_id'], ObjectId):
                        db_post['_id'] = str(db_post['_id'])
                    all_entries.append(db_post)
        except Exception as e:
            logger.error(f"Failed to retrieve posts from database: {str(e)}")
    
    # Save raw data to JSON file
    save_raw_data(all_entries, TARGET_USERNAME)
    
    # Generate educational analysis report
    generate_analysis_report(all_entries, TARGET_USERNAME)
    
    logger.info("Analysis complete. Summary:")
    logger.info(f"- Total videos found: {len(video_posts)}")
    logger.info(f"- Newly processed: {processed_count}")
    logger.info(f"- Skipped (already in DB): {skipped_count}")
    logger.info(f"- Failed: {failed_count}")
    logger.info("Files have been created:")
    logger.info(f"1. Raw data: {TARGET_USERNAME}_raw_data.json")
    logger.info(f"2. Educational analysis: {TARGET_USERNAME}_educational_analysis.md")
    if db_manager:
        logger.info(f"3. Database: MongoDB collection {DB_NAME}.{COLLECTION_NAME}")

if __name__ == "__main__":
    main()