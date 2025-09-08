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

# load_dotenv()#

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

# Language selection state
class LanguageStates(StatesGroup):
    waiting_for_language = State()

# Language support system
class LanguageManager:
    def __init__(self):
        self.translations = {
            'en': {
                'welcome': "Hi {name}, how are you doing?",
                'add_usage': "Usage: /add <code> <name>",
                'file_exists': "A file with name '{name}' already exists. Please use a different name or remove the existing one.",
                'no_courses_found': "No courses found with code {code}",
                'select_course': "Please select a course by replying with the number:\n\n",
                'file_added': "File {name} added successfully with {rows} students",
                'session_expired': "Session expired. Please start over with /add command.",
                'invalid_choice': "Invalid choice. Please choose a number between 1 and {max}.",
                'download_error': "Unable to download the file. Please check the link.",
                'timeout_error': "The request timed out. The server might be busy. Please try again later.",
                'excel_error': "Error processing the Excel file. Please try again.",
                'valid_number': "Please enter a valid number.",
                'error_occurred': "An error occurred. Please try again.",
                'list_empty': "List is empty",
                'monitored_files': "Your monitored files:\n\n",
                'monitored_for': "Monitored for: {days} days",
                'course_info': "Course: {name} - {session} - {day} - {time}",
                'auto_delete_notice': "⚠️ NOTE: Files monitored for more than 90 days will be automatically deleted.",
                'remove_usage': "Usage: /remove <name>",
                'file_removed': "File {name} removed successfully",
                'file_not_found': "File {name} not found in list",
                'unauthorized': "You are not authorized to use this command.",
                'broadcast_prompt': "You are about to send a message to all users. Please enter your broadcast message:",
                'broadcast_empty': "Empty message. Broadcast canceled.",
                'broadcasting': "Broadcasting message to all users...",
                'broadcast_completed': "Broadcast completed:\n- Sent to: {success} users\n- Failed: {fail} users",
                'stats_title': "📊 SYSTEM STATISTICS 📊\n\n",
                'total_users': "Total users: {count}",
                'active_users': "Active users: {count}",
                'total_files': "Total files monitored: {count}",
                'system_uptime': "System uptime: {uptime}",
                'help_text': """
Available commands:
    /start - Start the bot
    /add <code> <name> - Add a new file to monitor
    /list - List all monitored files
    /remove <name> - Remove a file from monitoring
    /language - Change language
    /donate - Support the developer
    /help - Show this help message
    """,
                'admin_commands': """
Admin commands:
    /broadcast - Send a message to all users
    /stats - View system statistics
    """,
                'donate_text': """
💝 SUPPORT THE DEVELOPER 💝

If you find this bot helpful, consider supporting its development:

💳 PayPal: https://paypal.me/H3SHAM03
☕ Buy Me a Coffee: https://coff.ee/h3sham
📱 Instapay: @h3sham03
📞 Vodafone Cash: +201001500921

Your support helps keep this bot running and free for everyone! 🙏

Thank you for using CUFE Courses Watcher Bot! ❤️
    """,
                'bad_news': "Bad News!\nFile {name} has been updated from {old} to {new}",
                'good_news': "Good News!\nFile {name} has been updated from {old} to {new}",
                'cleanup_notification': "Some of your monitored files have been automatically deleted after 90 days of monitoring. Use /list to see your current files.",
                'unknown_command': "I don't understand that command. Try /help for a list of commands.",
                'technical_difficulties': "Hello! I'm experiencing some technical difficulties. Please try again in a moment.",
                'language_prompt': "🌐 Please select your language / يرجى اختيار لغتك:\n\n1. English\n2. العربية",
                'language_changed': "Language changed to English ✅",
                'invalid_language': "Invalid choice. Please choose 1 for English or 2 for Arabic."
            },
            'ar': {
                'welcome': "ازيك يا {name}، عامل ايه؟",
                'add_usage': "الاستخدام: /add <الكود> <الاسم>",
                'file_exists': "يوجد ملف بالاسم '{name}' بالفعل. يرجى استخدام اسم مختلف أو حذف الملف الموجود.",
                'no_courses_found': "مفيش مادة حاليا بالكود {code}",
                'select_course': "يرجى اختيار المادة بالرد بكود المادة:\n\n",
                'file_added': "تم إضافة الملف {name} بنجاح و فيه {rows} طالب مسجلها",
                'session_expired': "انتهت صلاحية الجلسة. يرجى البدء من جديد باستخدام أمر /add.",
                'invalid_choice': "اختيار غير صحيح. يرجى اختيار رقم بين 1 و {max}.",
                'download_error': "لا يمكن تحميل الملف. يرجى التحقق من الرابط.",
                'timeout_error': "انتهت مهلة الطلب. قد يكون الخادم مشغولاً. يرجى المحاولة مرة أخرى لاحقاً.",
                'excel_error': "خطأ في معالجة ملف الإكسل. يرجى المحاولة مرة أخرى.",
                'valid_number': "يرجى إدخال رقم صحيح.",
                'error_occurred': "حدث خطأ. يرجى المحاولة مرة أخرى.",
                'list_empty': "القائمة فارغة",
                'monitored_files': "الملفات المراقبة:\n\n",
                'monitored_for': "مراقب لمدة: {days} يوم",
                'course_info': "المادة: {name} - {session} - {day} - {time}",
                'auto_delete_notice': "⚠️ ملاحظة: الملفات المراقبة لأكثر من 90 يوماً سيتم حذفها تلقائياً.",
                'remove_usage': "الاستخدام: /remove <الاسم>",
                'file_removed': "تم حذف الملف {name} بنجاح",
                'file_not_found': "الملف {name} غير موجود في القائمة",
                'unauthorized': "غير مصرح لك باستخدام هذا الأمر.",
                'broadcast_prompt': "أنت على وشك إرسال رسالة لجميع المستخدمين. يرجى إدخال رسالة البث:",
                'broadcast_empty': "رسالة فارغة. تم إلغاء البث.",
                'broadcasting': "جاري بث الرسالة لجميع المستخدمين...",
                'broadcast_completed': "تم إكمال البث:\n- تم الإرسال إلى: {success} مستخدم\n- فشل: {fail} مستخدم",
                'stats_title': "📊 إحصائيات النظام 📊\n\n",
                'total_users': "إجمالي المستخدمين: {count}",
                'active_users': "المستخدمون النشطون: {count}",
                'total_files': "إجمالي الملفات المراقبة: {count}",
                'system_uptime': "وقت تشغيل النظام: {uptime}",
                'help_text': """
الأوامر المتاحة:
    /start - بدء تشغيل البوت
    /add <الكود> <الاسم> - إضافة ملف جديد للمراقبة
    /list - عرض جميع الملفات المراقبة
    /remove <الاسم> - حذف ملف من المراقبة
    /language - تغيير اللغة
    /donate - دعم المطور
    /help - عرض هذه الرسالة
    """,
                'admin_commands': """
أوامر المشرف:
    /broadcast - إرسال رسالة لجميع المستخدمين
    /stats - عرض إحصائيات النظام
    """,
                'donate_text': """
💝 ادعم المطور 💝

إذا كان هذا البوت مفيداً لك، فكر في دعم تطويره:

💳 PayPal: https://paypal.me/H3SHAM03
☕ Buy Me a Coffee: https://coff.ee/h3sham
📱 Instapay: @h3sham03
📞 فودافون كاش: +201001500921

دعمك يساعد في الحفاظ على هذا البوت مجانياً للجميع! 🙏

شكراً لاستخدام بوت مراقب مواد هندسة القاهرة! ❤️
    """,
                'bad_news': "أخبار سيئة!\nتم تحديث الملف {name} من {old} إلى {new}",
                'good_news': "أخبار جيدة!\nتم تحديث الملف {name} من {old} إلى {new}",
                'cleanup_notification': "تم حذف بعض ملفاتك المراقبة تلقائياً بعد 90 يوماً من المراقبة. استخدم /list لرؤية ملفاتك الحالية.",
                'unknown_command': "لا أفهم هذا الأمر. جرب /help لقائمة الأوامر.",
                'technical_difficulties': "مرحباً! أواجه بعض الصعوبات التقنية. يرجى المحاولة مرة أخرى بعد قليل.",
                'language_prompt': "🌐 Please select your language / يرجى اختيار لغتك:\n\n1. English\n2. العربية",
                'language_changed': "تم تغيير اللغة إلى العربية ✅",
                'invalid_language': "اختيار غير صحيح. يرجى اختيار 1 للإنجليزية أو 2 للعربية."
            }
        }
    
    def get_user_language(self, user_id):
        """Get user's preferred language from database"""
        try:
            user = safe_mongo_operation(users_collection.find_one, {'user_id': user_id})
            return user.get('language', 'en') if user else 'en'
        except Exception as e:
            logger.error(f"Error getting user language: {e}")
            return 'en'
    
    def set_user_language(self, user_id, language):
        """Set user's preferred language in database"""
        try:
            safe_mongo_operation(
                users_collection.update_one,
                {'user_id': user_id},
                {'$set': {'language': language}},
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error setting user language: {e}")
    
    def get_text(self, user_id, key, **kwargs):
        """Get translated text for user"""
        language = self.get_user_language(user_id)
        text = self.translations.get(language, self.translations['en']).get(key, key)
        return text.format(**kwargs) if kwargs else text
    
    def detect_language_from_message(self, text):
        """Simple language detection based on Arabic characters"""
        arabic_chars = sum(1 for char in text if '\u0600' <= char <= '\u06FF')
        return 'ar' if arabic_chars > len(text) * 0.3 else 'en'

# Initialize language manager
lang_manager = LanguageManager()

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
            # Detect language from user's first message or use default
            detected_lang = lang_manager.detect_language_from_message(message.text) if message.text else 'en'
            
            safe_mongo_operation(users_collection.insert_one, {
                'user_id': user_id,
                'username': message.from_user.username,
                'first_name': message.from_user.first_name,
                'last_name': message.from_user.last_name,
                'language': detected_lang,
                'created_at': datetime.datetime.now()
            })
            logger.info(f"New user registered: {user_id} ({message.from_user.username}) with language {detected_lang}")
        
        welcome_text = lang_manager.get_text(user_id, 'welcome', name=message.from_user.first_name)
        bot.reply_to(message, welcome_text)
    except Exception as e:
        logger.error(f"Error in send_welcome: {e}", exc_info=True)
        fallback_text = lang_manager.get_text(user_id, 'technical_difficulties')
        bot.reply_to(message, fallback_text)

@bot.message_handler(commands=['language'])
def language_command(message):
    """Handle language selection command"""
    user_id = message.from_user.id
    
    try:
        prompt_text = lang_manager.get_text(user_id, 'language_prompt')
        bot.reply_to(message, prompt_text)
        bot.set_state(user_id, LanguageStates.waiting_for_language, message.chat.id)
    except Exception as e:
        logger.error(f"Error in language_command: {e}", exc_info=True)
        bot.reply_to(message, "Error occurred. Please try again.")

@bot.message_handler(state=LanguageStates.waiting_for_language, content_types=['text'])
def handle_language_choice(message):
    """Handle language selection"""
    user_id = message.from_user.id
    
    try:
        choice = message.text.strip()
        
        if choice == '1':
            lang_manager.set_user_language(user_id, 'en')
            bot.reply_to(message, lang_manager.get_text(user_id, 'language_changed'))
        elif choice == '2':
            lang_manager.set_user_language(user_id, 'ar')
            bot.reply_to(message, lang_manager.get_text(user_id, 'language_changed'))
        else:
            invalid_text = lang_manager.get_text(user_id, 'invalid_language')
            bot.reply_to(message, invalid_text)
            return
        
        bot.delete_state(user_id, message.chat.id)
        logger.info(f"User {user_id} changed language to {'English' if choice == '1' else 'Arabic'}")
        
    except Exception as e:
        logger.error(f"Error in handle_language_choice: {e}", exc_info=True)
        bot.reply_to(message, "Error occurred. Please try again.")
        bot.delete_state(user_id, message.chat.id)

@bot.message_handler(commands=['add'])
def add_excel_link(message):
    try:
        user_id = message.from_user.id
        args = get_args(message.text)
        if len(args) < 2:
            usage_text = lang_manager.get_text(user_id, 'add_usage')
            bot.reply_to(message, usage_text)
            return
            
        code = args[0]
        name = ' '.join(args[1:])
                
        logger.info(f"User {user_id} trying to add course with code {code}, name {name}")
        
        # Check if file with same name already exists
        existing_file = safe_mongo_operation(
            files_collection.find_one, 
            {'user_id': user_id, 'name': name}
        )
        
        if existing_file:
            exists_text = lang_manager.get_text(user_id, 'file_exists', name=name)
            bot.reply_to(message, exists_text)
            return
        
        # Start the course selection process
        courses = course_manager.find_courses_by_code(code)
        if not courses:
            no_courses_text = lang_manager.get_text(user_id, 'no_courses_found', code=code)
            bot.reply_to(message, no_courses_text)
            logger.info(f"No courses found with code {code} for user {user_id}")
            return
            
        # Store the course data and name for later use
        user_course_data[user_id] = {
            'courses': courses,
            'name': name,
            'timestamp': time.time()
        }
        
        # Send the choices to the user
        choice_text = lang_manager.get_text(user_id, 'select_course')
        for i, course in enumerate(courses):
            choice_text += f"{i+1}. {course['name']} - {course['session']} - {course['day']} {course['time']}\n"
        
        logger.info(f"Sending {len(courses)} course choices to user {user_id}")
        bot.send_message(message.chat.id, choice_text)
        
        # Set state to waiting for choice
        bot.set_state(user_id, CourseSelectionStates.waiting_for_choice, message.chat.id)
        
    except Exception as e:
        logger.error(f"Error in add_excel_link: {e}", exc_info=True)
        error_text = lang_manager.get_text(message.from_user.id, 'error_occurred')
        bot.reply_to(message, error_text)

@bot.message_handler(state=CourseSelectionStates.waiting_for_choice, content_types=['text'])
def handle_course_choice(message):
    """Handle the user's course selection"""
    logger.info(f"Received selection: {message.text} from user {message.from_user.id}")
    try:
        user_id = message.from_user.id
        choice = int(message.text.strip()) - 1
        
        logger.info(f"User {user_id} selected choice {choice+1}")
        
        if user_id not in user_course_data or time.time() - user_course_data[user_id].get('timestamp', 0) > 300:  # 5 minutes timeout
            session_expired_text = lang_manager.get_text(user_id, 'session_expired')
            bot.reply_to(message, session_expired_text)
            bot.delete_state(user_id, message.chat.id)
            logger.warning(f"Session expired for user {user_id}")
            if user_id in user_course_data:
                del user_course_data[user_id]
            return
            
        courses = user_course_data[user_id]['courses']
        name = user_course_data[user_id]['name']
        
        if choice < 0 or choice >= len(courses):
            invalid_text = lang_manager.get_text(user_id, 'invalid_choice', max=len(courses))
            bot.reply_to(message, invalid_text)
            logger.warning(f"User {user_id} made invalid choice: {choice+1}")
            return
            
        selected_course = courses[choice]
        link = selected_course['link']
        
        logger.info(f"User {user_id} selected course: {selected_course['name']}, link: {link}")
        
        # Process the Excel file with timeout
        try:
            response = requests.get(link, timeout=10)
            if response.status_code != 200:
                download_error_text = lang_manager.get_text(user_id, 'download_error')
                bot.reply_to(message, download_error_text)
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
            success_text = lang_manager.get_text(user_id, 'file_added', name=name, rows=row_count)
            bot.reply_to(message, success_text)
            
        except requests.Timeout:
            logger.error(f"Timeout downloading file from {link}")
            timeout_text = lang_manager.get_text(user_id, 'timeout_error')
            bot.reply_to(message, timeout_text)
        except Exception as e:
            logger.error(f"Error processing Excel file: {e}", exc_info=True)
            excel_error_text = lang_manager.get_text(user_id, 'excel_error')
            bot.reply_to(message, excel_error_text)
            
        # Clean up temporary data and reset state
        if user_id in user_course_data:
            del user_course_data[user_id]
        bot.delete_state(user_id, message.chat.id)
        
    except ValueError as ve:
        logger.warning(f"ValueError in handle_course_choice: {ve}")
        valid_number_text = lang_manager.get_text(message.from_user.id, 'valid_number')
        bot.reply_to(message, valid_number_text)
    except Exception as e:
        logger.error(f"Exception in handle_course_choice: {e}", exc_info=True)
        error_text = lang_manager.get_text(message.from_user.id, 'error_occurred')
        bot.reply_to(message, error_text)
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
                        cleanup_text = lang_manager.get_text(user_id, 'cleanup_notification')
                        bot.send_message(user_id, cleanup_text)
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
                    
                    user_id = file['user_id']
                    if current_rows > old_row_count:
                        message_text = lang_manager.get_text(user_id, 'bad_news', 
                                                           name=file['name'], 
                                                           old=old_row_count, 
                                                           new=current_rows)
                        logger.info(f"File {file['name']} for user {user_id} updated: {old_row_count} -> {current_rows} (increased)")
                    else:
                        message_text = lang_manager.get_text(user_id, 'good_news', 
                                                           name=file['name'], 
                                                           old=old_row_count, 
                                                           new=current_rows)
                        logger.info(f"File {file['name']} for user {user_id} updated: {old_row_count} -> {current_rows} (decreased)")
                    
                    try:
                        bot.send_message(user_id, message_text)
                    except Exception as e:
                        logger.error(f"Failed to send notification to user {user_id}: {e}")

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
            empty_text = lang_manager.get_text(user_id, 'list_empty')
            bot.reply_to(message, empty_text)
            return
        
        text = lang_manager.get_text(user_id, 'monitored_files')
        for i, file in enumerate(files):
            text += f"{i+1}. {lang_manager.get_text(user_id, 'name' if lang_manager.get_user_language(user_id) == 'ar' else 'Name')}: {file['name']}\n"
            text += f"   {lang_manager.get_text(user_id, 'rows' if lang_manager.get_user_language(user_id) == 'ar' else 'Rows')}: {file['row_count']}\n"
            
            # Add days since creation if available
            if 'created_at' in file:
                days_monitored = (datetime.datetime.now() - file['created_at']).days
                monitored_text = lang_manager.get_text(user_id, 'monitored_for', days=days_monitored)
                text += f"   {monitored_text}\n"
            
            # Add course info if available
            if 'course_info' in file:
                course = file['course_info']
                course_text = lang_manager.get_text(user_id, 'course_info',
                                                  name=course.get('name', 'N/A'),
                                                  session=course.get('session', 'N/A'),
                                                  day=course.get('day', 'N/A'),
                                                  time=course.get('time', 'N/A'))
                text += f"   {course_text}\n"
            
            text += "\n"
        
        # Add notice about 90-day policy
        notice_text = lang_manager.get_text(user_id, 'auto_delete_notice')
        text += notice_text
        
        bot.reply_to(message, text)
    except Exception as e:
        logger.error(f"Error in links_list: {e}", exc_info=True)
        error_text = lang_manager.get_text(user_id, 'error_occurred')
        bot.reply_to(message, error_text)

@bot.message_handler(commands=['remove'])
def remove_excel_link(message):
    try:
        user_id = message.from_user.id
        
        if len(get_args(message.text)) == 0:
            usage_text = lang_manager.get_text(user_id, 'remove_usage')
            bot.reply_to(message, usage_text)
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
            removed_text = lang_manager.get_text(user_id, 'file_removed', name=name)
            bot.reply_to(message, removed_text)
        else:
            logger.warning(f"File {name} not found for user {user_id}")
            not_found_text = lang_manager.get_text(user_id, 'file_not_found', name=name)
            bot.reply_to(message, not_found_text)
            
    except Exception as e:
        logger.error(f"Error in remove_excel_link: {e}", exc_info=True)
        error_text = lang_manager.get_text(message.from_user.id, 'error_occurred')
        bot.reply_to(message, error_text)

def is_admin(user_id):
    """Check if the user is the admin"""
    return ADMIN_ID and user_id == ADMIN_ID

@bot.message_handler(commands=['broadcast'])
def broadcast_command(message):
    """Handle the broadcast command - admin only"""
    user_id = message.from_user.id
    
    if not is_admin(user_id):
        logger.warning(f"Unauthorized broadcast attempt by user {user_id}")
        unauthorized_text = lang_manager.get_text(user_id, 'unauthorized')
        bot.reply_to(message, unauthorized_text)
        return
    
    logger.info(f"Admin {user_id} initiated broadcast")
    prompt_text = lang_manager.get_text(user_id, 'broadcast_prompt')
    bot.reply_to(message, prompt_text)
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
        empty_text = lang_manager.get_text(user_id, 'broadcast_empty')
        bot.reply_to(message, empty_text)
        bot.delete_state(user_id, message.chat.id)
        return
    
    # Add a header to the broadcast message
    formatted_message = f"📢 ANNOUNCEMENT FROM ADMIN:\n\n{broadcast_text}"
    
    # Start broadcasting in a separate thread to avoid blocking
    threading.Thread(target=send_broadcast, args=(formatted_message, user_id)).start()
    
    broadcasting_text = lang_manager.get_text(user_id, 'broadcasting')
    bot.reply_to(message, broadcasting_text)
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
        result_text = lang_manager.get_text(admin_id, 'broadcast_completed', success=success_count, fail=fail_count)
        bot.send_message(admin_id, result_text)
        logger.info(f"Broadcast completed. Success: {success_count}, Failed: {fail_count}")
        
    except Exception as e:
        logger.error(f"Error in broadcast operation: {e}", exc_info=True)
        bot.send_message(admin_id, f"Error during broadcast: {str(e)}")

@bot.message_handler(commands=['stats'])
def stats_command(message):
    """Show system statistics - admin only"""
    user_id = message.from_user.id
    
    if not is_admin(user_id):
        unauthorized_text = lang_manager.get_text(user_id, 'unauthorized')
        bot.reply_to(message, unauthorized_text)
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
        
        stats_text = lang_manager.get_text(user_id, 'stats_title')
        stats_text += lang_manager.get_text(user_id, 'total_users', count=users_count) + "\n"
        stats_text += lang_manager.get_text(user_id, 'active_users', count=active_users_count) + "\n"
        stats_text += lang_manager.get_text(user_id, 'total_files', count=files_count) + "\n"
        stats_text += lang_manager.get_text(user_id, 'system_uptime', uptime=get_uptime())
        
        bot.reply_to(message, stats_text)
        logger.info(f"Admin {user_id} requested statistics")
        
    except Exception as e:
        logger.error(f"Error retrieving statistics: {e}", exc_info=True)
        error_text = lang_manager.get_text(user_id, 'error_occurred')
        bot.reply_to(message, error_text)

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
    user_id = message.from_user.id
    help_text = lang_manager.get_text(user_id, 'help_text')
    
    # Add admin commands if the user is an admin
    if is_admin(user_id):
        admin_commands = lang_manager.get_text(user_id, 'admin_commands')
        help_text += admin_commands
    
    bot.reply_to(message, help_text)

@bot.message_handler(commands=['donate'])
def donate_command(message):
    """Show donation information"""
    user_id = message.from_user.id
    donate_text = lang_manager.get_text(user_id, 'donate_text')
    
    bot.reply_to(message, donate_text)
    logger.info(f"User {user_id} accessed donate information")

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
    elif current_state == LanguageStates.waiting_for_language.name:
        handle_language_choice(message)
    else:
        unknown_text = lang_manager.get_text(user_id, 'unknown_command')
        bot.reply_to(message, unknown_text)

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
