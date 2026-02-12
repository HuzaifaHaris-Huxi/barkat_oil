@echo off
cd %~dp0

echo Activating virtual environment...
call venv\Scripts\activate

echo Changing directory to Django project...
cd barkat_wholesale

echo Starting Django development server...
start http://127.0.0.1:8000/
python manage.py runserver

pause
