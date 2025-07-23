import telebot
import requests
import pandas as pd
from io import BytesIO
import sys
import threading
import os
import time
import logging
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telebot.handler_backends import State, StatesGroup
from telebot.storage import StateMemoryStorage
from pymongo import MongoClient, errors as mongo_errors
from telebot.custom_filters import StateFilter
import datetime
import backoff
import signal
import functools

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler("excelwatcher.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("ExcelWatcher")

# load_dotenv()

# Get admin ID from environment variable
ADMIN_ID = os.getenv('ADMIN_ID')
if ADMIN_ID:
    try:
        ADMIN_ID = int(ADMIN_ID)
        logger.info(f"Admin ID configured: {ADMIN_ID}")
    except ValueError:
        logger.error("Invalid ADMIN_ID in environment variables. Must be an integer.")
        ADMIN_ID = None
else:
    logger.warning("No ADMIN_ID set in environment variables. Broadcast feature disabled.")

# MongoDB connection with proper retry and pooling settings
def get_mongo_client():
    try:
        # Configure MongoDB client with connection pooling and timeouts
        client = MongoClient(
            os.getenv('MONGO_URI'),
            maxPoolSize=10,
            minPoolSize=1,
            maxIdleTimeMS=45000,
            connectTimeoutMS=5000,
            serverSelectionTimeoutMS=5000,
            waitQueueTimeoutMS=5000,
            retryWrites=True
        )
        # Test connection
        client.admin.command('ping')
        logger.info("Successfully connected to MongoDB")
        return client
    except Exception as e:
        logger.critical(f"Error connecting to MongoDB: {e}")
        raise

# Initialize MongoDB client
try:
    mongo_client = get_mongo_client()
    db = mongo_client['ExcelWatcher']
    users_collection = db['users']
    files_collection = db['files']
    
    # Create indexes for faster queries
    users_collection.create_index("user_id", unique=True)
    files_collection.create_index([("user_id", 1), ("name", 1)], unique=True)
    files_collection.create_index("last_checked", sparse=True)
except Exception as e:
    logger.critical(f"Error setting up MongoDB: {e}")
    sys.exit(1)

# Define states for conversation
class CourseSelectionStates(StatesGroup):
    waiting_for_choice = State()

# Broadcast state for admin
class BroadcastStates(StatesGroup):
    waiting_for_message = State()

# Initialize bot with state storage
state_storage = StateMemoryStorage()
BOT_TOKEN = os.getenv('BOT_TOKEN')
bot = telebot.TeleBot(BOT_TOKEN, state_storage=state_storage)
# Store temporary course data while waiting for user selection
user_course_data = {}

# Safe MongoDB operations with retry for transient errors
@backoff.on_exception(backoff.expo, 
                     (mongo_errors.AutoReconnect, 
                      mongo_errors.NetworkTimeout, 
                      mongo_errors.ConnectionFailure),
                     max_tries=5)
def safe_mongo_operation(operation, *args, **kwargs):
    """Executes MongoDB operations with retry logic for transient errors"""
    try:
        return operation(*args, **kwargs)
    except (mongo_errors.AutoReconnect, mongo_errors.NetworkTimeout, 
            mongo_errors.ConnectionFailure) as e:
        logger.warning(f"MongoDB connection issue: {e}, retrying...")
        raise
    except Exception as e:
        logger.error(f"MongoDB operation error: {e}")
        raise

# Load course data with caching
class CourseDataManager:
    def __init__(self):
        self.base_url = 'https://std.eng.cu.edu.eg/'
        self.courses_data = None
        self.last_update = None
        self.update_interval = 3600  # 1 hour

    def get_courses_data(self):
        """Get course data with caching"""
        current_time = time.time()
        if self.courses_data is None or self.last_update is None or \
           (current_time - self.last_update) > self.update_interval:
            logger.info("Refreshing course data from website")
            try:
                response = requests.get(f'{self.base_url}ClassList.aspx?s=1', timeout=10)
                soup = BeautifulSoup(response.content, 'html.parser')
                self.courses_data = soup
                self.last_update = current_time
            except Exception as e:
                logger.error(f"Error fetching course data: {e}")
                if self.courses_data is None:
                    raise
        return self.courses_data

    def find_courses_by_code(self, code):
        """Find courses by code with optimized search"""
        try:
            soup = self.get_courses_data()
            code = code.upper()
            matching_cells = soup.find_all('td', string=lambda text: text and text.strip() == code)
            
            if not matching_cells:
                return None
                
            # Get the parent tr for each matching td
            matching_rows = [cell.parent for cell in matching_cells]
            results = []
            
            # Build the results list
            for row in matching_rows:
                cells = row.find_all('td')
                if len(cells) < 7:
                    continue
                    
                try:
                    link_elem = cells[-1].find('a', href=True)
                    if not link_elem:
                        continue
                        
                    link = self.base_url + link_elem.get('href')
                    
                    course_info = {
                        'code': cells[0].text.strip(),
                        'name': cells[1].text.strip(),
                        'session': cells[3].text.strip(),
                        'day': cells[4].text.strip(),
                        'time': f"{cells[5].text.strip()}-{cells[6].text.strip()}",
                        'link': link
                    }
                    
                    results.append(course_info)
                except Exception as e:
                    logger.warning(f"Error processing course row: {e}")
                    continue
                
            return results
        except Exception as e:
            logger.error(f"Error finding courses: {e}", exc_info=True)
            return None

# Initialize course data manager
course_manager = CourseDataManager()

def get_args(message):
    return message.split()[1:]

@bot.message_handler(commands=['start', 'hello'])
def send_welcome(message):
    # Check if user exists, if not create them
    user_id = message.from_user.id
    
    try:
        user = safe_mongo_operation(users_collection.find_one, {'user_id': user_id})
        
        if not user:
            safe_mongo_operation(users_collection.insert_one, {
                'user_id': user_id,
                'username': message.from_user.username,
                'first_name': message.from_user.first_name,
                'last_name': message.from_user.last_name,
                'created_at': datetime.datetime.now()
            })
            logger.info(f"New user registered: {user_id} ({message.from_user.username})")
        
        bot.reply_to(message, f"Hi {message.from_user.first_name}, how are you doing?")
    except Exception as e:
        logger.error(f"Error in send_welcome: {e}", exc_info=True)
        bot.reply_to(message, "Hello! I'm experiencing some technical difficulties. Please try again in a moment.")

@bot.message_handler(commands=['add'])
def add_excel_link(message):
    try:
        args = get_args(message.text)
        if len(args) < 2:
            bot.reply_to(message, "Usage: /add <code> <name>")
            return
            
        code = args[0]
        name = ' '.join(args[1:])
                
        logger.info(f"User {message.from_user.id} trying to add course with code {code}, name {name}")
        
        # Check if file with same name already exists
        existing_file = safe_mongo_operation(
            files_collection.find_one, 
            {'user_id': message.from_user.id, 'name': name}
        )
        
        if existing_file:
            bot.reply_to(message, f"A file with name '{name}' already exists. Please use a different name or remove the existing one.")
            return
        
        # Start the course selection process
        courses = course_manager.find_courses_by_code(code)
        if not courses:
            bot.reply_to(message, f"No courses found with code {code}")
            logger.info(f"No courses found with code {code} for user {message.from_user.id}")
            return
            
        # Store the course data and name for later use
        user_course_data[message.from_user.id] = {
            'courses': courses,
            'name': name,
            'timestamp': time.time()  # Add timestamp for expiration
        }
        
        # Send the choices to the user
        choice_text = "Please select a course by replying with the number:\n\n"
        for i, course in enumerate(courses):
            choice_text += f"{i+1}. {course['name']} - {course['session']} - {course['day']} {course['time']}\n"
        
        logger.info(f"Sending {len(courses)} course choices to user {message.from_user.id}")
        bot.send_message(message.chat.id, choice_text)
        
        # Set state to waiting for choice
        bot.set_state(message.from_user.id, CourseSelectionStates.waiting_for_choice, message.chat.id)
        
    except Exception as e:
        logger.error(f"Error in add_excel_link: {e}", exc_info=True)
        bot.reply_to(message, "An error occurred. Please try again later.")

@bot.message_handler(state=CourseSelectionStates.waiting_for_choice, content_types=['text'])
def handle_course_choice(message):
    """Handle the user's course selection"""
    logger.info(f"Received selection: {message.text} from user {message.from_user.id}")
    try:
        user_id = message.from_user.id
        choice = int(message.text.strip()) - 1
        
        logger.info(f"User {user_id} selected choice {choice+1}")
        
        if user_id not in user_course_data or time.time() - user_course_data[user_id].get('timestamp', 0) > 300:  # 5 minutes timeout
            bot.reply_to(message, "Session expired. Please start over with /add command.")
            bot.delete_state(user_id, message.chat.id)
            logger.warning(f"Session expired for user {user_id}")
            if user_id in user_course_data:
                del user_course_data[user_id]
            return
            
        courses = user_course_data[user_id]['courses']
        name = user_course_data[user_id]['name']
        
        if choice < 0 or choice >= len(courses):
            bot.reply_to(message, f"Invalid choice. Please choose a number between 1 and {len(courses)}.")
            logger.warning(f"User {user_id} made invalid choice: {choice+1}")
            return
            
        selected_course = courses[choice]
        link = selected_course['link']
        
        logger.info(f"User {user_id} selected course: {selected_course['name']}, link: {link}")
        
        # Process the Excel file with timeout
        try:
            response = requests.get(link, timeout=10)
            if response.status_code != 200:
                bot.reply_to(message, "Unable to download the file. Please check the link.")
                logger.error(f"Failed to download file from {link}: Status code {response.status_code}")
                return
                
            df = pd.read_excel(BytesIO(response.content))
            row_count = len(df.axes[0])
            
            # Store file data in MongoDB with proper timestamp
            file_doc = {
                'user_id': user_id,
                'name': name,
                'link': link,
                'row_count': row_count,
                'username': message.from_user.username,
                'created_at': datetime.datetime.now(),
                'last_checked': datetime.datetime.now(),
                'course_info': selected_course
            }
            
            # Use upsert to avoid duplicates
            result = safe_mongo_operation(
                files_collection.update_one,
                {'user_id': user_id, 'name': name},
                {'$set': file_doc},
                upsert=True
            )
            
            logger.info(f"File {name} added successfully for user {user_id}, with {row_count} rows")
            bot.reply_to(message, f"File {name} added successfully with {row_count} rows")
            
        except requests.Timeout:
            logger.error(f"Timeout downloading file from {link}")
            bot.reply_to(message, "The request timed out. The server might be busy. Please try again later.")
        except Exception as e:
            logger.error(f"Error processing Excel file: {e}", exc_info=True)
            bot.reply_to(message, "Error processing the Excel file. Please try again.")
            
        # Clean up temporary data and reset state
        if user_id in user_course_data:
            del user_course_data[user_id]
        bot.delete_state(user_id, message.chat.id)
        
    except ValueError as ve:
        logger.warning(f"ValueError in handle_course_choice: {ve}")
        bot.reply_to(message, "Please enter a valid number.")
    except Exception as e:
        logger.error(f"Exception in handle_course_choice: {e}", exc_info=True)
        bot.reply_to(message, "An error occurred. Please try again.")
        bot.delete_state(message.from_user.id, message.chat.id)
        if message.from_user.id in user_course_data:
            del user_course_data[message.from_user.id]

def check_files_batch(files_batch):
    """Process a batch of files more efficiently"""
    results = []
    
    for file in files_batch:
        try:
            file_id = file['_id']
            
            # Update last_checked timestamp first to avoid repeated checks on failure
            safe_mongo_operation(
                files_collection.update_one,
                {'_id': file_id},
                {'$set': {'last_checked': datetime.datetime.now()}},
                upsert=True
            )
            
            response = requests.get(file['link'], timeout=10)
            df = pd.read_excel(BytesIO(response.content))
            current_rows = len(df.axes[0])
            
            result = {
                'file': file,
                'current_rows': current_rows,
                'success': True
            }
            results.append(result)
            
        except Exception as e:
            logger.error(f"Error checking file {file.get('name', 'unknown')}: {e}")
            results.append({
                'file': file,
                'success': False,
                'error': str(e)
            })
    
    return results

def cleanup_old_files():
    """Delete files that have been monitored for more than 90 days"""
    logger.info("Starting cleanup of old files")
    
    while True:
        try:
            # Calculate the cutoff date (90 days ago)
            cutoff_date = datetime.datetime.now() - datetime.timedelta(days=90)
            
            # Find files older than 90 days
            old_files = safe_mongo_operation(
                files_collection.find,
                {'created_at': {'$lt': cutoff_date}}
            )
            
            deleted_count = 0
            notification_sent = set()
            
            # Process and delete old files
            for file in old_files:
                user_id = file.get('user_id')
                file_name = file.get('name', 'Unknown')
                
                # Delete the file from the database
                safe_mongo_operation(
                    files_collection.delete_one,
                    {'_id': file['_id']}
                )
                deleted_count += 1
                
                # Send notification to user if we haven't already in this cleanup cycle
                if user_id and user_id not in notification_sent:
                    try:
                        bot.send_message(
                            user_id, 
                            f"Some of your monitored files have been automatically deleted after 90 days of monitoring. "
                            f"Use /list to see your current files."
                        )
                        notification_sent.add(user_id)
                    except Exception as e:
                        logger.error(f"Failed to send cleanup notification to user {user_id}: {e}")
            
            if deleted_count > 0:
                logger.info(f"Deleted {deleted_count} files that were older than 90 days")
            
            # Run once a week
            time.sleep(7 * 24 * 60 * 60)  # 7 days
            
        except Exception as e:
            logger.error(f"Error in cleanup_old_files: {e}", exc_info=True)
            # If there's an error, still wait before trying again
            time.sleep(24 * 60 * 60)  # 1 day

def check_list():
    """Check files for updates with improved efficiency"""
    logger.info("Starting background thread for file checking")
    
    # Cleanup routine for stale user_course_data
    def cleanup_stale_data():
        current_time = time.time()
        stale_keys = []
        for user_id, data in user_course_data.items():
            if current_time - data.get('timestamp', 0) > 600:  # 10 minutes
                stale_keys.append(user_id)
        
        for key in stale_keys:
            del user_course_data[key]
            logger.info(f"Cleaned up stale course data for user {key}")
    
    while True:
        try:
            # Cleanup stale data
            cleanup_stale_data()
            
            # Process files in batches for better efficiency
            batch_size = 10
            cursor = safe_mongo_operation(
                files_collection.find,
                sort=[('last_checked', 1)],  # Check oldest files first
                limit=batch_size
            )
            files_batch = list(cursor)
            if not files_batch:
                logger.info("No files to check, sleeping")
                time.sleep(60)
                continue
                
            logger.info(f"Checking batch of {len(files_batch)} files for updates")
            
            # Process the batch
            results = check_files_batch(files_batch)
            
            # Handle results
            for result in results:
                if not result['success']:
                    continue
                    
                file = result['file']
                current_rows = result['current_rows']
                old_row_count = file['row_count']
                
                if current_rows != old_row_count:
                    # Update row count in database
                    safe_mongo_operation(
                        files_collection.update_one,
                        {'_id': file['_id']},
                        {'$set': {'row_count': current_rows}}
                    )
                    
                    if current_rows > old_row_count:
                        message = f"Bad News!\nFile {file['name']} has been updated from {old_row_count} to {current_rows}"
                        logger.info(f"File {file['name']} for user {file['user_id']} updated: {old_row_count} -> {current_rows} (increased)")
                    else:
                        message = f"Good News!\nFile {file['name']} has been updated from {old_row_count} to {current_rows}"
                        logger.info(f"File {file['name']} for user {file['user_id']} updated: {old_row_count} -> {current_rows} (decreased)")
                    
                    try:
                        bot.send_message(file['user_id'], message)
                    except Exception as e:
                        logger.error(f"Failed to send notification to user {file['user_id']}: {e}")
            
            # Sleep between batches to avoid rate limiting
            time.sleep(5)
            
        except Exception as e:
            logger.error(f"Error in check_list main loop: {e}", exc_info=True)
            time.sleep(60)  # Wait a minute before trying again

@bot.message_handler(commands=['list'])
def links_list(message):
    user_id = message.from_user.id
    
    try:
        # Get all files for this user from MongoDB
        files = list(safe_mongo_operation(
            files_collection.find, 
            {'user_id': user_id}
        ))
        
        if not files:
            bot.reply_to(message, 'List is empty')
            return
        
        text = 'Your monitored files:\n\n'
        for i, file in enumerate(files):
            text += f"{i+1}. Name: {file['name']}\n"
            text += f"   Rows: {file['row_count']}\n"
            
            # Add days since creation if available
            if 'created_at' in file:
                days_monitored = (datetime.datetime.now() - file['created_at']).days
                text += f"   Monitored for: {days_monitored} days\n"
            
            # Add course info if available
            if 'course_info' in file:
                course = file['course_info']
                text += f"   Course: {course.get('name', 'N/A')} - {course.get('session', 'N/A')} - {course.get('day', 'N/A')} - {course.get('time', 'N/A')}\n"
            
            text += "\n"
        
        # Add notice about 90-day policy
        text += "⚠️ NOTE: Files monitored for more than 90 days will be automatically deleted."
        
        bot.reply_to(message, text)
    except Exception as e:
        logger.error(f"Error in links_list: {e}", exc_info=True)
        bot.reply_to(message, "An error occurred while retrieving your files. Please try again later.")

@bot.message_handler(commands=['remove'])
def remove_excel_link(message):
    try:
        user_id = message.from_user.id
        
        if len(get_args(message.text)) == 0:
            bot.reply_to(message, "Usage: /remove <name>")
            return
            
        name = ' '.join(get_args(message.text))
        
        logger.info(f"User {user_id} trying to remove file {name}")
        
        # Find and remove the file from MongoDB
        result = safe_mongo_operation(
            files_collection.delete_one,
            {'user_id': user_id, 'name': name}
        )
        
        if result.deleted_count > 0:
            logger.info(f"File {name} removed successfully for user {user_id}")
            bot.reply_to(message, f"File {name} removed successfully")
        else:
            logger.warning(f"File {name} not found for user {user_id}")
            bot.reply_to(message, f"File {name} not found in list")
            
    except Exception as e:
        logger.error(f"Error in remove_excel_link: {e}", exc_info=True)
        bot.reply_to(message, "An error occurred while removing the file. Please try again later.")

def is_admin(user_id):
    """Check if the user is the admin"""
    return ADMIN_ID and user_id == ADMIN_ID

@bot.message_handler(commands=['broadcast'])
def broadcast_command(message):
    """Handle the broadcast command - admin only"""
    user_id = message.from_user.id
    
    if not is_admin(user_id):
        logger.warning(f"Unauthorized broadcast attempt by user {user_id}")
        bot.reply_to(message, "You are not authorized to use this command.")
        return
    
    logger.info(f"Admin {user_id} initiated broadcast")
    bot.reply_to(message, "You are about to send a message to all users. Please enter your broadcast message:")
    bot.set_state(user_id, BroadcastStates.waiting_for_message, message.chat.id)

@bot.message_handler(state=BroadcastStates.waiting_for_message, content_types=['text'])
def handle_broadcast_message(message):
    """Process the broadcast message from admin"""
    user_id = message.from_user.id
    
    if not is_admin(user_id):
        bot.delete_state(user_id, message.chat.id)
        return
    
    broadcast_text = message.text
    if not broadcast_text or broadcast_text.strip() == "":
        bot.reply_to(message, "Empty message. Broadcast canceled.")
        bot.delete_state(user_id, message.chat.id)
        return
    
    # Add a header to the broadcast message
    formatted_message = f"📢 ANNOUNCEMENT FROM ADMIN:\n\n{broadcast_text}"
    
    # Start broadcasting in a separate thread to avoid blocking
    threading.Thread(target=send_broadcast, args=(formatted_message, user_id)).start()
    
    bot.reply_to(message, "Broadcasting message to all users...")
    bot.delete_state(user_id, message.chat.id)

def send_broadcast(message_text, admin_id):
    """Send broadcast message to all users"""
    try:
        # Get all users from the database
        users = list(safe_mongo_operation(users_collection.find, {}, {'user_id': 1}))
        total_users = len(users)
        success_count = 0
        fail_count = 0
        
        logger.info(f"Starting broadcast to {total_users} users")
        
        for user in users:
            try:
                user_id = user.get('user_id')
                if user_id and user_id != admin_id:  # Don't send to admin
                    bot.send_message(user_id, message_text)
                    success_count += 1
                    # Add a small delay to avoid hitting rate limits
                    time.sleep(0.1)
            except Exception as e:
                logger.error(f"Failed to send broadcast to user {user.get('user_id')}: {e}")
                fail_count += 1
        
        # Report results back to admin
        result_message = f"Broadcast completed:\n- Sent to: {success_count} users\n- Failed: {fail_count} users"
        bot.send_message(admin_id, result_message)
        logger.info(f"Broadcast completed. Success: {success_count}, Failed: {fail_count}")
        
    except Exception as e:
        logger.error(f"Error in broadcast operation: {e}", exc_info=True)
        bot.send_message(admin_id, f"Error during broadcast: {str(e)}")

@bot.message_handler(commands=['stats'])
def stats_command(message):
    """Show system statistics - admin only"""
    user_id = message.from_user.id
    
    if not is_admin(user_id):
        bot.reply_to(message, "You are not authorized to use this command.")
        return
    
    try:
        users_count = safe_mongo_operation(users_collection.count_documents, {})
        files_count = safe_mongo_operation(files_collection.count_documents, {})
        
        # Get some aggregate statistics
        active_users = safe_mongo_operation(
            files_collection.aggregate,
            [{"$group": {"_id": "$user_id", "count": {"$sum": 1}}}, {"$count": "active_users"}]
        )
        active_users_count = next(active_users).get('active_users', 0) if active_users.alive else 0
        
        stats_text = (
            f"📊 SYSTEM STATISTICS 📊\n\n"
            f"Total users: {users_count}\n"
            f"Active users: {active_users_count}\n"
            f"Total files monitored: {files_count}\n"
            f"System uptime: {get_uptime()}"
        )
        
        bot.reply_to(message, stats_text)
        logger.info(f"Admin {user_id} requested statistics")
        
    except Exception as e:
        logger.error(f"Error retrieving statistics: {e}", exc_info=True)
        bot.reply_to(message, "Error retrieving statistics. Please try again later.")

# Track application start time for uptime calculation
app_start_time = time.time()

def get_uptime():
    """Calculate and format the application uptime"""
    uptime_seconds = int(time.time() - app_start_time)
    days, remainder = divmod(uptime_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    
    if days > 0:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    elif hours > 0:
        return f"{hours}h {minutes}m {seconds}s"
    elif minutes > 0:
        return f"{minutes}m {seconds}s"
    else:
        return f"{seconds}s"

@bot.message_handler(commands=['help'])
def help_command(message):
    help_text = """
Available commands:
    /start - Start the bot
    /add <code> <name> - Add a new file to monitor
    /list - List all monitored files
    /remove <name> - Remove a file from monitoring
    /help - Show this help message
    """
    
    # Add admin commands if the user is an admin
    if is_admin(message.from_user.id):
        admin_commands = """
Admin commands:
    /broadcast - Send a message to all users
    /stats - View system statistics
    """
        help_text += admin_commands
    
    bot.reply_to(message, help_text)

@bot.message_handler(func=lambda message: True)
def catch_all(message):
    """Catch all messages that don't match other handlers"""
    logger.debug(f"Received message: {message.text} from user {message.from_user.id}")
    user_id = message.from_user.id
    chat_id = message.chat.id
    
    # Check if user is in a state
    current_state = bot.get_state(user_id, chat_id)
    logger.debug(f"Current state for user {user_id}: {current_state}")
    
    if current_state == CourseSelectionStates.waiting_for_choice.name:
        handle_course_choice(message)
    else:
        bot.reply_to(message, "I don't understand that command. Try /help for a list of commands.")

# MongoDB connection monitoring
def check_mongo_connection():
    """Periodically check MongoDB connection and reconnect if needed"""
    global mongo_client, db, users_collection, files_collection
    
    while True:
        try:
            # Ping MongoDB to check connection
            mongo_client.admin.command('ping')
            time.sleep(60)  # Check every minute
        except Exception as e:
            logger.error(f"MongoDB connection lost: {e}")
            try:
                # Try to reconnect
                mongo_client = get_mongo_client()
                db = mongo_client['ExcelWatcher']
                users_collection = db['users']
                files_collection = db['files']
                logger.info("Successfully reconnected to MongoDB")
            except Exception as reconnect_error:
                logger.critical(f"Failed to reconnect to MongoDB: {reconnect_error}")
            time.sleep(5)  # Wait before next check

# Handle graceful shutdown
def signal_handler(sig, frame):
    logger.info("Received shutdown signal, closing connections...")
    try:
        mongo_client.close()
        logger.info("MongoDB connection closed")
    except Exception as e:
        logger.error(f"Error closing MongoDB connection: {e}")
    
    logger.info("Exiting application")
    sys.exit(0)

# Register signal handlers
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

# Add state filter
bot.add_custom_filter(StateFilter(bot))

# Start background threads
mongo_monitor_thread = threading.Thread(target=check_mongo_connection, daemon=True)
mongo_monitor_thread.start()

file_check_thread = threading.Thread(target=check_list, daemon=True)
file_check_thread.start()

# Start the cleanup thread
cleanup_thread = threading.Thread(target=cleanup_old_files, daemon=True)
cleanup_thread.start()
logger.info("File cleanup thread started")

# Start bot with automatic reconnection
logger.info("Starting Excel Watcher bot")
while True:
    try:
        logger.info("Bot polling started")
        bot.infinity_polling(timeout=60, long_polling_timeout=30)
    except Exception as e:
        logger.error(f"Bot polling error: {e}", exc_info=True)
        logger.info("Reconnecting in 10 seconds...")
        time.sleep(10)
