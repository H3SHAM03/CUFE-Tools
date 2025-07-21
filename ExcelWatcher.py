import telebot
import requests
import pandas as pd
from io import BytesIO
import sys
import threading
import os
import time
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telebot.handler_backends import State, StatesGroup
from telebot.storage import StateMemoryStorage

load_dotenv()

# Define states for conversation
class CourseSelectionStates(StatesGroup):
    waiting_for_choice = State()

# Initialize bot with state storage
state_storage = StateMemoryStorage()
BOT_TOKEN = os.getenv('BOT_TOKEN')
bot = telebot.TeleBot(BOT_TOKEN, state_storage=state_storage)
users = []
user_data = {}
owner_links = []
# Store temporary course data while waiting for user selection
user_course_data = {}

response = requests.get('https://std.eng.cu.edu.eg/ClassList.aspx?s=1')
base_url = 'https://std.eng.cu.edu.eg/'

soup = BeautifulSoup(response.content, 'html.parser')

def get_args(message):
    return message.split()[1:]

@bot.message_handler(commands=['start', 'hello'])
def send_welcome(message):
    user_data[f'{message.from_user.id}'] = []
    bot.reply_to(message, f"Hi {message.from_user.first_name}, how are you doing?")
    if message.from_user.username not in users:
        users.append(message.from_user.username)
        save_data()

@bot.message_handler(commands=['add'])
def add_excel_link(message):
    try:
        args = get_args(message.text)
        if len(args) < 2:
            bot.reply_to(message, "Usage: /add <code> <name>")
            return
            
        code = args[0]
        name = ''
        for i in args[1:]:
            name += i
            if i != args[-1]:
                name += ' '
                
        # Start the course selection process
        courses = find_courses(code, message)
        if not courses:
            bot.reply_to(message, f"No courses found with code {code}")
            return
            
        # Store the course data and name for later use
        user_course_data[message.from_user.id] = {
            'courses': courses,
            'name': name
        }
        
        # Set state to waiting for choice
        bot.set_state(message.from_user.id, CourseSelectionStates.waiting_for_choice, message.chat.id)
        
    except Exception as e:
        print(e)
        bot.reply_to(message, "Usage: /add <code> <name>")

def find_courses(input_code, message):
    """Find courses matching the input code and return the data"""
    input_code = input_code.upper()
    matching_cells = soup.find_all('td', string=lambda text: text and text.strip() == input_code)
    
    if not matching_cells:
        return None
        
    # Get the parent tr for each matching td
    matching_rows = [cell.parent for cell in matching_cells]
    results = []
    choices = []
    
    # Build the choices list
    for row in matching_rows:
        cells = row.find_all('td')
        link = base_url + cells[-1].find('a', href=True).get('href')
        
        course_info = {
            'code': cells[0].text.strip(),
            'name': cells[1].text.strip(),
            'session': cells[3].text.strip(),
            'day': cells[4].text.strip(),
            'time': f"{cells[5].text.strip()}-{cells[6].text.strip()}",
            'link': link
        }
        
        results.append(course_info)
        
    if results:
        # Send the choices to the user
        choice_text = "Please select a course by replying with the number:\n\n"
        for i, course in enumerate(results):
            choice_text += f"{i+1}. {course['name']} - {course['session']} - {course['day']} {course['time']}\n"
        
        print(f"Sending course choices to user {message.from_user.id}")
        bot.send_message(message.chat.id, choice_text)
        print(f"Setting state to waiting_for_choice for user {message.from_user.id}")
        bot.set_state(message.from_user.id, CourseSelectionStates.waiting_for_choice, message.chat.id)
        return results
    
    return None

@bot.message_handler(state=CourseSelectionStates.waiting_for_choice, content_types=['text'])
def handle_course_choice(message):
    """Handle the user's course selection"""
    print(f"Received selection: {message.text} from user {message.from_user.id}")
    try:
        user_id = message.from_user.id
        choice = int(message.text.strip()) - 1
        
        print(f"User {user_id} selected choice {choice+1}")
        print(f"Available user course data: {list(user_course_data.keys())}")
        
        if user_id not in user_course_data:
            bot.reply_to(message, "Session expired. Please start over with /add command.")
            bot.delete_state(user_id, message.chat.id)
            return
            
        courses = user_course_data[user_id]['courses']
        name = user_course_data[user_id]['name']
        
        print(f"Found {len(courses)} courses for user {user_id}")
        
        if choice < 0 or choice >= len(courses):
            bot.reply_to(message, f"Invalid choice. Please choose a number between 1 and {len(courses)}.")
            return
            
        selected_course = courses[choice]
        link = selected_course['link']
        
        print(f"Selected course: {selected_course['name']}, link: {link}")
        
        # Now process the link like in the original function
        response = requests.get(link)
        if response.status_code != 200:
            bot.reply_to(message, "Unable to download the file. Please check the link.")
        else:
            df = pd.read_excel(BytesIO(response.content))
            row_count = len(df.axes[0])
            
            if f'{user_id}' not in user_data:
                user_data[f'{user_id}'] = []
                
            user_data[f'{user_id}'].append({
                'name': name, 
                'link': link, 
                'row_count': row_count, 
                'username': message.from_user.username
            })
            
            bot.reply_to(message, f"File {name} added successfully")
            save_data()
            
        # Clean up temporary data and reset state
        if user_id in user_course_data:
            del user_course_data[user_id]
        bot.delete_state(user_id, message.chat.id)
        
    except ValueError as ve:
        print(f"ValueError: {ve}")
        bot.reply_to(message, "Please enter a valid number.")
    except Exception as e:
        print(f"Exception in handle_course_choice: {e}")
        bot.reply_to(message, "An error occurred. Please try again.")
        bot.delete_state(message.from_user.id, message.chat.id)

def check_list():
    while True:
        for key in list(user_data.keys()):
            for i in user_data[key]:
                try:
                    response = requests.get(i['link'])
                    df = pd.read_excel(BytesIO(response.content))
                    if len(df.axes[0]) > i['row_count']:
                        bot.send_message(key,f"Bad News!\nFile {i['name']} has been updated from {i['row_count']} to {len(df.axes[0])}")
                    elif len(df.axes[0]) < i['row_count']:
                        bot.send_message(key,f"Good News!\nFile {i['name']} has been updated from {i['row_count']} to {len(df.axes[0])}")
                    i['row_count'] = len(df.axes[0])
                except Exception as e:
                    print(e)
                

@bot.message_handler(commands=['list'])
def links_list(message):
    text = ''
    for i,link in enumerate(user_data[f'{message.from_user.id}']):
        text = text + f'{i+1}. ' + f'Name: {link["name"]}\nLink: {link["link"]}\nNumber of rows: {link["row_count"]}\n\n'
    if text != '':
        bot.reply_to(message,text)
    else:
        bot.reply_to(message,'List is empty')
    print(user_data)
    print(users)

@bot.message_handler(commands=['remove'])
def remove_excel_link(message):
    try:
        name = get_args(message.text)[0]
        name = ''
        for i in get_args(message.text)[0:]:
            name += i
            if i != get_args(message.text)[-1]:
                name += ' '
        for i in user_data[f'{message.from_user.id}']:
            if i['name'] == name:
                user_data[f'{message.from_user.id}'].remove(i)
                bot.reply_to(message,f"File {name} removed successfully")
                save_data()
                return
        bot.reply_to(message,f"File {name} not found in list")
    except Exception as e:
        print(e)
        bot.reply_to(message,"Usage: /remove <name>")

def save_data():
    try:
        with open('user data.txt','w') as f:
            f.write(str(user_data))
    except Exception as e:
        print(e)

def read_data():
    try:
        f = open('user data.txt','r')
    except:
        open('user data.txt','x')
        f = open('user data.txt','r')
    data = f.read()
    global user_data
    if data == '':
        user_data = {}
        f.close()
    else:
        user_data = eval(data)
        f.close()        

read_data()
t = threading.Thread(target=check_list)
t.start()

@bot.message_handler(func=lambda message: True)
def catch_all(message):
    """Catch all messages that don't match other handlers"""
    print(f"Received message: {message.text}")
    user_id = message.from_user.id
    chat_id = message.chat.id
    
    # Check if user is in a state
    current_state = bot.get_state(user_id, chat_id)
    print(f"Current state for user {user_id}: {current_state}")
    
    if current_state == CourseSelectionStates.waiting_for_choice.name:
        handle_course_choice(message)
    else:
        bot.reply_to(message, "I don't understand that command. Try /help for a list of commands.")

bot.infinity_polling()
