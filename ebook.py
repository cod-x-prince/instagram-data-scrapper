import os
from dotenv import load_dotenv
import pymongo
import logging
import google.generativeai as genai
from pymongo.errors import ConnectionFailure, ConfigurationError, OperationFailure
import tempfile
import subprocess
import tempfile

logger = logging.getLogger(__name__)

# --- CONFIGURATION ---
load_dotenv()
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
GEMINI_API_KEY = os.getenv("GOOGLE_API_KEY")
DB_NAME = "instagram_analysis"
TARGET_USERNAME = "purab_darda"
COLLECTION_NAME = f"user_{TARGET_USERNAME}"
# For testing, let's limit the number of transcripts
TRANSCRIPT_LIMIT = int(os.getenv("TRANSCRIPT_LIMIT", 100))
OUTPUT_MD_FILE = "ebook_content.md"
OUTPUT_PDF_FILE = f"{TARGET_USERNAME}_ebook.pdf"

# --- SETUP ---
logging.basicConfig(level=logging.INFO, format='%(levelname)-8s %(message)s')
logger = logging.getLogger(__name__)

if not GEMINI_API_KEY:
    logger.critical("Ensure GOOGLE_API_KEY is in your .env file.")
    exit()

try:
    genai.configure(api_key=GEMINI_API_KEY)
except Exception as e:
    logger.error(f"Error configuring Google AI client: {e}")
    exit()

def aggregate_transcripts():
    """Connects to MongoDB and aggregates all valid transcripts."""
    logger.info("Connecting to MongoDB...")
    client = None
    try:
        client = pymongo.MongoClient(MONGO_URI)
        # Verify connection
        client.admin.command('ping')
        db = client[DB_NAME]
        collection = db[COLLECTION_NAME]
        logger.info(f"Successfully connected to collection '{COLLECTION_NAME}'.")
    except ConnectionFailure:
        logger.error("Failed to connect to MongoDB: Connection refused")
        return None
    except ConfigurationError as e:
        logger.error(f"MongoDB configuration error: {e}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error connecting to MongoDB: {e}")
        return None

    logger.info(f"Fetching up to {TRANSCRIPT_LIMIT} transcripts from the database...")
    try:
        query_filter = {
            'full_transcript': {
                '$exists': True, 
                '$ne': '',
                '$not': {'$in': ["NO SPEECH DETECTED", "An unknown error occurred during processing."]}
            }
        }
        projection = {'full_transcript': 1, 'date': 1}
        documents = collection.find(query_filter, projection).sort('date', pymongo.ASCENDING).limit(TRANSCRIPT_LIMIT)
        transcripts = [doc['full_transcript'] for doc in documents]
        
        if not transcripts:
            logger.warning("No valid transcripts found in the database to process.")
            client.close()
            return None

        logger.info(f"Successfully fetched {len(transcripts)} transcripts.")
        raw_manuscript = "\n\n---\n\n".join(transcripts)
        word_count = len(raw_manuscript.split())
        logger.info(f"Manuscript created with approximately {word_count} words.")
        
        # Close the connection
        client.close()
        return raw_manuscript
        
    except OperationFailure as e:
        logger.error(f"MongoDB operation failed: {e}")
        if client:
            client.close()
        return None
    except Exception as e:
        logger.error(f"Unexpected error during transcript aggregation: {e}")
        if client:
            client.close()
        return None

def generate_ebook_content(manuscript):
    """Sends the manuscript to Gemini with the Master Prompt to generate the book."""
    logger.info("Initializing Gemini 1.5 Pro for e-book generation...")
    
    try:
        model = genai.GenerativeModel('models/gemini-1.5-pro-latest')
    except Exception as e:
        logger.error(f"Failed to initialize Gemini model: {e}")
        return None

    master_prompt = f"""
    Role & Context:
    You are an expert instructional designer and author specializing in transforming unstructured expert knowledge into clear, educational, and practical written materials for adult learners. Your focus is on finance and trading education.
    
    Primary Task:
    You will be provided with a raw, unordered collection of video transcripts from a financial content creator. Your task is to analyze these transcripts and synthesize them into a single, well-structured, and professional e-book that captures the creator's core strategy and teachings.

    E-Book Specifications:

    Title: "The Core Principles of Trading: An Analysis of {TARGET_USERNAME}'s Strategy"

    Audience: Aspiring and novice traders seeking a structured understanding of a proven strategy.

    Tone: Professional, clear, and educational. Avoid overly promotional language; focus on practical, actionable wisdom distilled from the content.

    Format: The entire output must be a single, complete document in Markdown format.

    Required Structure & Content Guidelines:

    Title Page:
    Generate a compelling title and an engaging subtitle that reflects the creator's unique value proposition.

    Table of Contents:
    Create a logical, flowing ToC with 5-7 chapters.
    Chapters should progress from foundational concepts (e.g., mindset, basic principles) to practical application (e.g., specific strategies, risk management) and finally to higher-level execution (e.g., trade analysis, psychology).
    The structure must tell a coherent story and be derived directly from the themes present in the transcripts.

    Introduction:
    Hook the reader by explaining the importance of having a structured trading philosophy.
    Introduce the content creator ({TARGET_USERNAME}) and their credibility/unique perspective.
    Clearly state the book's purpose: to distill their video teachings into a actionable, written guide.
    Provide a brief overview of what the reader will learn and how the book is structured.

    Chapters:
    For each chapter in the ToC:
    Chapter Introduction: Start with a paragraph that introduces the chapter's topic and why it is critical within the overall trading framework.
    Content Synthesis: Weave together all relevant information from across the transcripts to create a flowing, original narrative that explains the topic thoroughly. Do not just list disjointed points; create a cohesive lesson.
    Use of Quotes: Strategically use direct quotes from the transcripts (enclosed in quotation marks) to emphasize key rules, illustrate points with the creator's unique voice, or provide concrete examples.
    Formatting: Use clear Markdown headings (## for chapter titles, ### for subheadings), bulleted lists for key takeaways, and bold text for critical concepts.

    **Elaboration and Pedagogy Mandate:**
    Your primary goal is to create a comprehensive educational resource. The provided transcripts are the source of the creator's core ideas, but they may be brief or repetitive. You are authorized and instructed to:
    - **Elaborate on Core Concepts:** When a key concept is mentioned (e.g., "Risk Management"), expand upon it. Provide detailed explanations, hypothetical examples, and analogies to ensure a novice trader can fully understand the topic.
    - **Create Structure Within Chapters:** Use the transcript quotes as springboards for deeper discussion. Build complete, flowing lessons around them.
    - **Fill in Logical Gaps:** If the transcripts mention "Step A" and "Step C" of a strategy but omit "Step B," use your expert knowledge of trading to fill in the logical gap in a way that is consistent with the creator's overall philosophy.
    - **Aim for Depth and Length:** The final output should be a detailed, instructional book of significant length, not a brief summary. Prioritize educational value and comprehensiveness above all else.

    Conclusion:
    Synthesize the most critical lessons from across all chapters into a concise summary of the creator's core trading philosophy.
    Reinforce the importance of discipline, a structured approach, and continuous learning.
    End with a forward-looking, empowering statement for the reader.

    Glossary of Key Terms:
    Identify at least 10-15 essential trading and finance terms mentioned throughout the transcripts (e.g., "Risk-Reward Ratio," "Technical Analysis," "Drawdown").
    Provide clear, simple definitions for each term to make the book accessible to beginners.

    Process Instructions:
    Analyze: First, thoroughly analyze the provided transcripts to identify key themes, recurring concepts, unique strategies, and the creator's fundamental philosophy.
    Structure: Based on this analysis, design the logical chapter structure (Table of Contents) that best organizes this knowledge.
    Synthesize: Write the content by synthesizing information from multiple video segments. Your goal is to create new, structured prose from the raw material, not to simply concatenate transcript snippets.
    Polish: Ensure the final output is a polished, complete, and standalone Markdown document ready for publishing.

    Input:
    ---
    {manuscript}
    ---
    """

    logger.info("Sending manuscript to Gemini. This may take a few minutes...")
    try:
        # --- ADDED: Generation Configuration to increase output limit ---
        generation_config = genai.types.GenerationConfig(
            # We are requesting the maximum possible output.
            # For many models this is 8192 tokens.
            max_output_tokens=8192 
        )

        response = model.generate_content(
            master_prompt,
            # Pass the new configuration to the API call
            generation_config=generation_config
        )
        
        # --- MODIFIED: Check for finish reason ---
        if response.candidates[0].finish_reason.name != "STOP":
             logger.warning(f"AI generation may be incomplete. Finish Reason: {response.candidates[0].finish_reason.name}")

        # Your existing validation logic...
        if response.prompt_feedback.block_reason:
            logger.error(f"Gemini API blocked the prompt. Reason: {response.prompt_feedback.block_reason.name}")
            return None
            
        if not response.text:
            logger.error("Received an empty text response from Gemini.")
            return None
            
        logger.info("Successfully received the generated e-book content from Gemini.")
        return response.text
        
    except Exception as e:
        logger.error(f"An error occurred during Gemini API call: {e}", exc_info=True)
        return None
    
def create_pdf_from_markdown(markdown_text, output_filename):
    """Converts a Markdown string to a professional PDF file using a refined pandoc command."""
    logger.info(f"Generating professional PDF with pandoc: {output_filename}...")
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False, encoding='utf-8') as temp_md:
        temp_md.write(markdown_text)
        temp_md_path = temp_md.name

    try:
        # --- The Final, Professional Pandoc Command ---
        command = [
            'pandoc',
            temp_md_path,
            '-o', output_filename,
            '--pdf-engine=xelatex',
            # --- ADDED: More robust typesetting options ---
            '-V', 'documentclass=book',      # Use a standard book class for better formatting
            '-V', 'mainfont=Calibri',    # Use a font with excellent Unicode support
            '-V', 'geometry:margin=1in',     # Set 1-inch page margins
            '--toc'                          # Generate the table of contents
        ]
        
        # Execute the command
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        
        logger.info(f"Successfully created professional PDF: '{output_filename}'")
        return True
    except FileNotFoundError:
        logger.critical("`pandoc` not found. Please ensure it is installed and in your system's PATH.")
        return False
    except subprocess.CalledProcessError as e:
        logger.error(f"Pandoc failed to create PDF. Ensure MiKTeX is installed and fully updated.")
        # Print the detailed error from pandoc for better debugging
        logger.error(f"Pandoc stderr: {e.stderr}")
        return False
    except Exception as e:
        logger.error(f"An unexpected error occurred during PDF creation: {e}", exc_info=True)
        return False
    finally:
        # Clean up the temporary file
        if os.path.exists(temp_md_path):
            os.unlink(temp_md_path)

if __name__ == "__main__":
    manuscript = aggregate_transcripts()
    
    if manuscript:
        ebook_markdown = generate_ebook_content(manuscript)
        if ebook_markdown:
            # First, save the raw Markdown content for review
            try:
                with open(OUTPUT_MD_FILE, "w", encoding="utf-8") as f:
                    f.write(ebook_markdown)
                logger.info(f"Successfully saved Markdown content to '{OUTPUT_MD_FILE}'.")
                
                # Final PDF conversion step
                if create_pdf_from_markdown(ebook_markdown, OUTPUT_PDF_FILE):
                    logger.info("E-book generation completed successfully!")
                else:
                    logger.error("PDF creation failed, but Markdown file was saved.")
                    
            except IOError as e:
                logger.error(f"Failed to write output file: {e}")
        else:
            logger.error("Failed to generate e-book content.")
    else:
        logger.error("Could not create manuscript. Halting process.")