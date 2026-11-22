import os
import pickle
import googleapiclient.discovery
import googleapiclient.http
from dotenv import load_dotenv

load_dotenv()

TOKEN_PICKLE_FILE = "scripts/youtube_token.pickle"
BANNER_PATH = "/mnt/c/Users/humbe/OneDrive - hwbcleaning.com/gemini_projects/HWB-COMPANY/HWB-IT/HWB-IT-WEBSITE/static/hwb-corporate-intranet-banner.png"

# Public Commercial Cleaning Channel Profile (Zero Internal Jargon / Zero External Beta Links)
NEW_DESCRIPTION = (
    "HWB Cleaning Services LLC provides dependable commercial cleaning, industrial warehouse floor scrubbing, "
    "daycare disinfection, and 3-phase post-construction final cleaning across Dallas-Fort Worth and the State of Texas. "
    "This channel shows real commercial cleaning crews, heavy floor-care machines, and practical facility maintenance tips "
    "in action—helping facility managers, warehouse leaders, school directors, and general contractors protect their buildings "
    "and keep sites safe without disrupting daily operations. "
    "Request a 15-minute facility walkthrough in Texas at https://www.hwbcleaning.com/get-quote or call (214) 586-0257."
)

NEW_KEYWORDS = (
    '"commercial cleaning" "warehouse floor scrubbing" "industrial floor cleaning" "Tennant M20" '
    '"Tennant S20" "ride on floor scrubber" "post construction cleaning" "VCT strip and wax" '
    '"daycare cleaning" "Dallas Fort Worth commercial cleaning" "facility maintenance tips" '
    '"janitorial services Texas" "floor care equipment"'
)

def update_channel_branding():
    print("--- SigmaFidelity: Executing YouTube Channel Overhaul ---")
    
    with open(TOKEN_PICKLE_FILE, 'rb') as token:
        creds = pickle.load(token)

    youtube = googleapiclient.discovery.build("youtube", "v3", credentials=creds)

    # 1. Fetch current channel info to get the ID
    channels_res = youtube.channels().list(part="id,brandingSettings", mine=True).execute()
    channel_id = channels_res['items'][0]['id']
    
    # 2. Upload the Banner (Requires 2 steps: Insert then Update)
    print("Step 1: Uploading New Institutional Banner...")
    try:
        banner_insert_res = youtube.channelBanners().insert(
            media_body=googleapiclient.http.MediaFileUpload(BANNER_PATH, mimetype='image/png')
        ).execute()
        banner_url = banner_insert_res['url']
        print(f"SUCCESS: Banner uploaded. Resource URL: {banner_url}")
    except Exception as e:
        print(f"WARNING: Banner upload failed: {str(e)}")
        banner_url = None

    # 3. Update Channel Metadata (Description, Keywords, Banner)
    print("Step 2: Injecting SEO-Optimized Metadata...")
    
    # Prepare the update body
    branding_body = {
        "id": channel_id,
        "brandingSettings": {
            "channel": {
                "description": NEW_DESCRIPTION,
                "keywords": NEW_KEYWORDS,
                "country": "US"
            }
        }
    }
    
    if banner_url:
        branding_body["brandingSettings"]["image"] = {"bannerExternalUrl": banner_url}

    update_res = youtube.channels().update(
        part="brandingSettings",
        body=branding_body
    ).execute()
    
    print(f"SUCCESS: Channel '{update_res['brandingSettings']['channel']['title']}' branding is now SigmaFidelity™ Compliant.")
    print("--- Overhaul Complete ---")

if __name__ == "__main__":
    update_channel_branding()
