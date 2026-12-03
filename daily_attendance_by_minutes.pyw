"""Convert meeting attendance codes to daily attendance codes based on instructional minutes present rather than a count of periods.

https://github.com/Philip-Greyson/D118-PS-Attendance-Dailies

Runs daily and reprocesses the last NUM_DAYS_BACK+1 days. For each student who has any absence-type meeting code on a given day, their full
schedule is pulled and the minutes they were actually present are totalled up from the bell schedule, ignoring anything excluded from ADA.
A student present for FULLDAY_CREDIT_MIN_MINUTES or more earns a full day and gets no absence code, one present for at least
HALFDAY_CREDIT_MIN_MINUTES earns a half day and gets the half-day absence code, and anything below that is a full-day absence.
Existing daily codes are overridden if the underlying meeting attendance has since changed (e.g. a parent
called in the next day to excuse an absence), and a final pass each day corrects students who no longer meet any threshold back to present.

Any student whose day needs human review (conflicting codes in one period, more than one absence type in a day, or a special day code alongside
other meeting codes) is written to a separate decisions log, which is emailed to ATTENDANCE_DECISION_EMAIL through the Gmail API at the end of the
run if it has anything in it. A test run writes no codes and sends that email to TEST_EMAIL instead.

Needs oracledb: pip install oracledb --upgrade
Needs the ACME PowerSchool library from https://easyregpro.com/acme.php
Needs the google-api-python-client, google-auth-httplib2 and the google-auth-oauthlib
pip install --upgrade google-api-python-client google-auth-httplib2 google-auth-oauthlib
"""

import base64
import datetime
import html
import json
import os
from email.message import EmailMessage
from email.utils import formataddr

import acme_powerschool
import oracledb
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# PowerSchool API credentials
D118_API_ID = os.environ.get("POWERSCHOOL_API_ID_2")
D118_API_SECRET = os.environ.get("POWERSCHOOL_API_SECRET_2")

# Database credentials
DB_UN = os.environ.get('POWERSCHOOL_READ_USER')
DB_PW = os.environ.get('POWERSCHOOL_DB_PASSWORD')
DB_CS = os.environ.get('POWERSCHOOL_PROD_DB')
API_URL = os.environ.get('POWERSCHOOL_PROD_URL')

# Configuration
SCHOOL_IDS = [1003, 1004]  # List of middle school IDs to process
HALFDAY_CREDIT_MIN_MINUTES = 150  # A student present for at least this many minutes earns a half day of credit, so they get the half-day absence code. Below this they get the full-day absence code
FULLDAY_CREDIT_MIN_MINUTES = 300  # A student present for at least this many minutes earns a full day of credit, so they get no daily absence code at all
EXCLUDE_NON_ADA_SECTIONS = True  # Whether to leave out classes excluded from ADA/ADM when totalling instructional minutes. This checks both the section and course level flags, since the two are not always kept in sync
NUM_DAYS_BACK = 7  # How many days prior to today to also reprocess on every run, in addition to today itself (e.g. 7 means today plus the 7 days before it = 8 total days processed)
SCRIPT_RUN_DATE = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)  # The real-world date this script is actually executed, used to anchor the day-lookback loop below and to timestamp any changes in updates
TODAY = SCRIPT_RUN_DATE  # The date currently being processed. This gets reassigned every pass through the day-lookback loop in __main__ below, so treat it as a moving pointer rather than a true constant, even though the rest of the functions in this file read it as a plain global

# define lists of meeting codes by type. Any meeting code that does not appear in one of the absence lists below is treated as the student being present for that period's minutes
UNEXCUSED_PERIOD_CODES = ['UP', 'UA', 'UH', 'SA']  # The meeting attendance codes to count as unexcused
EXCUSED_PERIOD_CODES = ['EP', 'AB', 'HA', 'CV']  # the meeting attendance codes to count as excused
SUSPENDED_PERIOD_CODES = ['OSS', 'OSSH']  # meeting attendance codes to count as suspensions
SPECIAL_ONLY_DAY_CODES = ['MH', 'HBT', 'HOS', 'DC', 'PRM']  # codes that if there are even one of, it will mark the day with the same code. These are typically special attendance codes that override any other attendance for the day. The middle schools do not use the TR, TH, or ME codes that the high school does
ELEARNING_PERIOD_CODES = ['PEL']  # e-learning present codes, which work in reverse of absences - the more minutes of these they have, the more of an e-learning day they get credit for

ATTENDANCE_DECISION_EMAIL = os.environ.get('ATTENDANCE_NOTIFICATIONS_EMAIL')

# Decision notification email configuration
DECISION_LOG_FILE = 'MiddleSchoolAttDecisionsLog.txt'  # separate log holding only the students that need a human decision, rewritten every run and emailed at the end if it is not empty
SCOPES = ['https://www.googleapis.com/auth/gmail.compose']  # Google API scopes used to send the email. If modifying these scopes, delete the token.json file so it gets regenerated
GOOGLE_CREDENTIALS_FILE = 'credentials.json'  # the OAuth client file downloaded from the Google Cloud project
GOOGLE_TOKEN_FILE = 'token.json'  # stores the access and refresh tokens, created automatically the first time the authorization flow is completed
FROM_NAME = 'D118 Attendance'  # the display name of the email that it will be sent from. This can differ from the actual account name that is used
FROM_ADDRESS = 'do_not_reply@d118.org'  # the email address it will come from. This needs to match whatever account is used to sign in to generate the token, otherwise it wont work
DECISION_EMAIL_SUBJECT = 'Middle School Attendance Decisions Needed'  # subject line of the notification email, the run date gets appended to the end of it

# map each absence type to its meeting codes and the daily codes it results in, so the minute processing can loop over types instead of repeating itself
ABSENCE_TYPES = {
    'excused': {'period_codes': EXCUSED_PERIOD_CODES, 'fullday_code': 'AB', 'halfday_code': 'HA'},
    'unexcused': {'period_codes': UNEXCUSED_PERIOD_CODES, 'fullday_code': 'UA', 'halfday_code': 'UH'},
    'suspension': {'period_codes': SUSPENDED_PERIOD_CODES, 'fullday_code': 'OSS', 'halfday_code': 'OSSH'},
}

ELEARNING_FULLDAY_PRESENT_CODE = 'PEL'  # The daily attendance code to apply for a full or half day of e-learning attendance
ADMIN_PRESENT_OVERRIDE_CODE = 'PRM'  # the code to override any existing code with if a student no longer meets any threshold and needs to be corrected back to present
ADMIN_OVERRIDE_CHECK_CODES = ['AB', 'HA', 'UA', 'UH', 'OSS', 'OSSH', *SPECIAL_ONLY_DAY_CODES]  # every daily code the end-of-day present override pass should look for when deciding if a student needs correcting back to present. E-learning/PEL is intentionally excluded from this list
OVERRIDE_EXISTING_DAYCODE = True  # Whether to override existing daily attendance codes for the day, so codes whose underlying meeting attendance has since changed get corrected

DRY_RUN = True  # If True, will not make any changes, just log what would be done
TEST_RUN = False  # If True, will not make any changes (same as a dry run), and the decisions email goes to TEST_EMAIL instead of the real recipient
TEST_EMAIL = ''  # the address the decisions email is sent to during a test run. Normally left blank, only filled in while testing

print(f'DBUG: DB Username: {DB_UN} | DB Password: {DB_PW} | DB Server: {DB_CS}')
print(f'DBUG: Dry Run is set to {DRY_RUN}')
print(f'DBUG: Test Run is set to {TEST_RUN}')

def create_daily_attendance(ps: any, school_id: int, calendar_day: int, student_id: int, year_id: int, attendance_code_id: int, comment: str, log: any) -> None:
    """Create or update a daily attendance record via PowerSchool API."""
    try:
        data = {
            "name": "Daily Attendance Automation",
            "record":[
                {
                    "name": "Daily Attendance Automation",
                    "tables":
                    {
                        "attendance": {
                            "attendance_codeid": str(attendance_code_id),
                            "calendar_dayid": str(calendar_day),
                            "schoolid": str(school_id),
                            "yearid": str(year_id),
                            "studentid": str(student_id),
                            "att_mode_code": "ATT_ModeDaily",
                            "att_comment": comment,
                            "att_date": TODAY.strftime('%Y-%m-%d'),
                            "programid": "0"
                        }
                    }
                }
            ]
        }
        result = ps.post('ws/attendance/daily_time', data=json.dumps(data))
        if result.status_code != 200:
            print(f'ERROR: Failed to create daily attendance for student ID {student_id}: {result} {result.text}')
            print(f'ERROR: Failed to create daily attendance for student ID {student_id}: {result} {result.text}', file=log)
    except Exception as er:
        print(f'ERROR while creating daily attendance for student ID {student_id}: {er}')
        print(f'ERROR while creating daily attendance for student ID {student_id}: {er}', file=log)

def get_attendance_code_id(cur: any, school_id: int, code: str) -> int | None:
    """Get the attendance code ID for a given attendance code and school for the current TODAY date, or None if it cannot be found (e.g. misconfiguration or a date outside any term)."""
    cur.execute('SELECT ac.id FROM attendance_code ac LEFT JOIN terms t ON ac.yearid = t.yearid \
                WHERE ac.att_code = :code AND ac.schoolid = :school AND t.isyearrec = 1 AND t.schoolid = :school \
                AND :today BETWEEN t.firstday AND t.lastday', code=code, school=school_id, today=TODAY)
    result = cur.fetchone()
    if result is not None:
        print(f'DBUG: Found attendance code ID: {result[0]} for code {code} at building {school_id}')
        print(f'DBUG: Found attendance code ID: {result[0]} for code {code} at building {school_id}', file=log)
        return result[0]
    else:
        print(f'ERROR: Could not find {code} attendance code at building {school_id} for {TODAY}')
        print(f'ERROR: Could not find {code} attendance code at building {school_id} for {TODAY}', file=log)
        return None

def get_year_id(cur: any, school_id: int) -> int | None:
    """Get the current year ID for a given school for the current TODAY date, or None if TODAY doesn't fall within any defined year (e.g. summer break)."""
    cur.execute('SELECT yearid FROM terms WHERE isyearrec = 1 AND schoolid = :school AND :today BETWEEN firstday AND lastday', school=school_id, today=TODAY)
    result = cur.fetchone()
    if result is not None:
        print(f'DBUG: Found current year ID: {result[0]} for building {school_id} for date {TODAY}')
        print(f'DBUG: Found current year ID: {result[0]} for building {school_id} for date {TODAY}', file=log)
        return result[0]
    else:
        print(f'ERROR: Could not find current year ID at building {school_id} for date {TODAY}, it may be summer break or the year has not been set up yet.')
        print(f'ERROR: Could not find current year ID at building {school_id} for date {TODAY}, it may be summer break or the year has not been set up yet.', file=log)
        return None

def get_calendar_day_info(cur: any, school_id: int) -> tuple | None:
    """Get the calendar day ID, bell schedule ID, and cycle day letter for a school on the current TODAY date, or None if it is not a school day at that building."""
    # calendar_day links a date to both the bell schedule (which defines the period start/end times used for the minute math) and the cycle day (which defines which sections meet)
    cur.execute('SELECT cd.id, cd.bell_schedule_id, cyd.letter FROM calendar_day cd \
                LEFT JOIN cycle_day cyd ON cd.cycle_day_id = cyd.id \
                WHERE cd.schoolid = :school AND cd.date_value = :today', school=school_id, today=TODAY)
    result = cur.fetchone()
    if result is not None and result[1] is not None and result[2] is not None:
        print(f'DBUG: Calendar day ID {result[0]}, bell schedule ID {result[1]}, cycle day letter {result[2]} for building {school_id} on {TODAY}')
        print(f'DBUG: Calendar day ID {result[0]}, bell schedule ID {result[1]}, cycle day letter {result[2]} for building {school_id} on {TODAY}', file=log)
        return (result[0], result[1], result[2])
    else:
        print(f'ERROR: Could not find a complete calendar day record for building {school_id} on {TODAY}, it is likely a non-attendance day')
        print(f'ERROR: Could not find a complete calendar day record for building {school_id} on {TODAY}, it is likely a non-attendance day', file=log)
        return None

def get_student_schedule(cur: any, student_id: int, student_number: str, school_id: int, bell_schedule_id: int, cycle_day_letter: str) -> list:
    """Get the student's scheduled periods for the current TODAY date as a list of dicts holding the period number, its length in minutes, and every section they are enrolled in during that period."""
    periods = {}  # period_number : dict holding that period's length and all of its section enrollments, since special ed students are often in both a general and an instructional section in the same period
    try:
        # cc holds the section enrollments, section_meeting says which cycle days and periods each section meets on, period maps the period number to the internal period ID,
        # and bell_schedule_items gives the start/end times for that period under the bell schedule in effect on this date
        # courses is joined with a LEFT JOIN rather than an INNER JOIN because course records are not always filed under the same school as their sections, and an inner join would silently drop those sections entirely
        query = 'SELECT cc.id, p.id, sm.period_number, bsi.start_time, bsi.end_time FROM cc \
                INNER JOIN section_meeting sm ON cc.sectionid = sm.sectionid \
                INNER JOIN sections s ON cc.sectionid = s.id \
                INNER JOIN period p ON sm.period_number = p.period_number AND p.schoolid = sm.schoolid AND p.year_id = sm.year_id \
                INNER JOIN bell_schedule_items bsi ON bsi.period_id = p.id AND bsi.bell_schedule_id = :bellsched \
                WHERE cc.studentid = :stuid AND cc.schoolid = :school AND sm.cycle_day_letter = :cycleletter \
                AND :today BETWEEN cc.dateenrolled AND cc.dateleft'
        if EXCLUDE_NON_ADA_SECTIONS:
            # skip anything excluded from ADA/ADM at either the section or the course level, since the two flags are not always kept in sync and either one means the class should not count toward instructional minutes
            # the course check deliberately matches on course number alone and ignores school, because course records are filed inconsistently (a course used at one building may have its record under another building or under the district)
            # and requiring the schools to match would leave the course flag unchecked for those, which is how lunch was slipping through and being counted as instructional minutes
            query = f'{query} AND s.exclude_ada = 0 \
                    AND NOT EXISTS (SELECT 1 FROM courses crs WHERE crs.course_number = s.course_number AND crs.exclude_ada = 1)'
        query = f'{query} ORDER BY sm.period_number'

        cur.execute(query, stuid=student_id, school=school_id, bellsched=bell_schedule_id, cycleletter=cycle_day_letter, today=TODAY)
        results = cur.fetchall()

        for row in results:
            period_number = row[2]
            if period_number not in periods:  # first section seen for this period, so record the period and how long it is
                period_minutes = int((row[4] - row[3]) / 60)  # bell schedule times are stored as seconds since midnight, so the difference divided by 60 is the length of the period in minutes
                periods[period_number] = {'period_number': period_number, 'minutes': period_minutes, 'sections': []}
            # every section in the period gets recorded, but the period's minutes are only counted once no matter how many sections it holds
            periods[period_number]['sections'].append({'ccid': row[0], 'periodid': row[1]})
    except Exception as er:
        print(f'ERROR while looking up the schedule for student number {student_number}: {er}')
        print(f'ERROR while looking up the schedule for student number {student_number}: {er}', file=log)

    # return the periods in order so the day reads from first period to last
    ordered_periods = []
    for period_number in sorted(periods.keys()):
        ordered_periods.append(periods[period_number])
    return ordered_periods

def get_student_meeting_codes(cur: any, student_id: int, student_number: str, school_id: int) -> dict:
    """Get all of a student's meeting attendance codes for the current TODAY date as a dict keyed by (ccid, periodid), so each scheduled section can be matched to whatever code it was given."""
    codes = {}  # (ccid, periodid) : att_code, letting the schedule and the attendance be lined up section by section
    try:
        # go against the attendance table joined to attendance_code rather than a view, so the ccid and periodid needed to match up with the schedule are definitely available
        # att_mode_code is hardcoded rather than bound, since this query only ever wants meeting-mode records and MODE is a reserved word that cannot be used as a bind variable name
        cur.execute("SELECT a.ccid, a.periodid, ac.att_code FROM attendance a \
                    INNER JOIN attendance_code ac ON a.attendance_codeid = ac.id \
                    WHERE a.studentid = :stuid AND a.schoolid = :school AND a.att_date = :today AND a.att_mode_code = 'ATT_ModeMeeting'", stuid=student_id, school=school_id, today=TODAY)
        for row in cur.fetchall():
            codes[(row[0], row[1])] = row[2]
    except Exception as er:
        print(f'ERROR while looking up meeting attendance codes for student number {student_number}: {er}')
        print(f'ERROR while looking up meeting attendance codes for student number {student_number}: {er}', file=log)
    return codes

def build_student_day(cur: any, student_id: int, student_number: str, school_id: int, bell_schedule_id: int, cycle_day_letter: str) -> dict | None:
    """Build the full minute picture of a student's day, returning their total scheduled minutes, minutes present, e-learning minutes, absent minutes by type, and any periods where two sections disagree on the absence code."""
    periods = get_student_schedule(cur, student_id, student_number, school_id, bell_schedule_id, cycle_day_letter)
    if not periods:  # no scheduled sections at all means there is nothing to measure them against
        print(f'WARN: Student number {student_number} has no scheduled sections at building {school_id} on {TODAY}, skipping the minute calculation')
        print(f'WARN: Student number {student_number} has no scheduled sections at building {school_id} on {TODAY}, skipping the minute calculation', file=log)
        return None

    period_codes = get_student_meeting_codes(cur, student_id, student_number, school_id)

    total_minutes = 0  # every scheduled minute of the day, used as the denominator when reporting and to spot unusually short schedules
    present_minutes = 0  # minutes in periods where the student was not marked with any absence code
    elearning_minutes = 0  # minutes in periods marked with an e-learning code, tracked separately since e-learning is a present code handled by its own pass
    absent_minutes = {}  # minutes of absence per type, so a day made up of more than one absence type can be detected
    for abs_type in ABSENCE_TYPES:
        absent_minutes[abs_type] = 0
    special_codes_found = set()  # any special override codes found in their day, so the special code pass can tell what to write
    code_conflicts = []  # periods where two sections carry different absence codes, which needs a human to sort out rather than the script picking one

    for period in periods:
        minutes = period['minutes']
        total_minutes = total_minutes + minutes

        # gather every code found across all the sections the student is enrolled in during this period
        # a student in both a general and an instructional section only gets marked by whichever teacher they were actually with, so the other section is usually blank
        found_codes = set()
        for section in period['sections']:
            code = period_codes.get((section['ccid'], section['periodid']))
            if code is not None:  # a section with no attendance record means nobody marked them, which counts as present
                found_codes.add(code)

        # narrow that down to just the codes that actually count as an absence, since a present code in one section never overrides an absence in another
        absence_codes_found = set()
        for code in found_codes:
            for type_info in ABSENCE_TYPES.values():
                if code in type_info['period_codes']:
                    absence_codes_found.add(code)

        if len(absence_codes_found) > 1:  # two sections in this period disagree on which absence code applies, which usually means an office entry was overwritten by a teacher
            conflict_codes = sorted(absence_codes_found)
            code_conflicts.append({'period_number': period['period_number'], 'codes': conflict_codes})
            present_minutes = present_minutes + minutes  # counted as present only so the totals stay sane, the conflict stops any daily code from being written anyway
            continue

        if absence_codes_found:  # exactly one absence code in the period, so it wins over any present code or blank section alongside it
            absence_code = absence_codes_found.pop()
            matched_type = None
            for abs_type, type_info in ABSENCE_TYPES.items():
                if absence_code in type_info['period_codes']:
                    matched_type = abs_type
                    break
            absent_minutes[matched_type] = absent_minutes[matched_type] + minutes
        else:  # no absence code anywhere in the period, so the student counts as present for these minutes
            present_minutes = present_minutes + minutes
            for code in found_codes:
                if code in ELEARNING_PERIOD_CODES:  # e-learning codes are present codes, but tracked separately so the e-learning pass can measure them
                    elearning_minutes = elearning_minutes + minutes
                    break  # only count the period's minutes once even if more than one section carries an e-learning code
            for code in found_codes:
                if code in SPECIAL_ONLY_DAY_CODES:  # note any special codes so the special day code pass knows this student has one
                    special_codes_found.add(code)

    return {'total_minutes': total_minutes, 'present_minutes': present_minutes, 'elearning_minutes': elearning_minutes, 'absent_minutes': absent_minutes,
            'special_codes': special_codes_found, 'code_conflicts': code_conflicts, 'scheduled_periods': len(periods)}

def get_existing_daily_code(cur: any, student_id: int, school_id: int) -> str | None:
    """Get the student's existing daily attendance code for the current TODAY date, or None if they do not have one yet."""
    cur.execute('SELECT att_code FROM pssis_attendance_daily WHERE studentid = :stuID AND schoolid = :school AND att_date = :today', stuID=student_id, school=school_id, today=TODAY)
    result = cur.fetchone()
    if result is not None and result[0] is not None:
        return result[0]
    else:
        return None

def apply_daily_code(ps: any, cur: any, stu_name: str, stu_num: str, stu_id: int, target_code: str, target_code_id: int, base_comment: str, calendar_day: int, year_id: int, school: int) -> None:
    """Write a daily attendance code for a student, skipping the API call entirely if they already have that exact code and noting the previous code in the comment when one is being replaced."""
    existing_code = get_existing_daily_code(cur, stu_id, school)

    if existing_code == target_code:  # already correctly coded, dont waste an API call re-writing the same value
        print(f'DBUG: Student {stu_name} with student number {stu_num} already has the correct daily code of {target_code}, skipping update')
        print(f'DBUG: Student {stu_name} with student number {stu_num} already has the correct daily code of {target_code}, skipping update', file=log)
        return

    if existing_code is not None and not OVERRIDE_EXISTING_DAYCODE:  # a different code exists but we are configured not to override it, warn and skip
        print(f'WARN: Student {stu_name} with student number {stu_num} already has a daily attendance record for today with code {existing_code}. Skipping creation of daily code {target_code} due to configuration of OVERRIDE_EXISTING_DAYCODE being {OVERRIDE_EXISTING_DAYCODE}.')
        print(f'WARN: Student {stu_name} with student number {stu_num} already has a daily attendance record for today with code {existing_code}. Skipping creation of daily code {target_code} due to configuration of OVERRIDE_EXISTING_DAYCODE being {OVERRIDE_EXISTING_DAYCODE}.', file=log)
        return

    if existing_code is not None:  # note what the code is changing from and when the correction was made, so the history is visible in PowerSchool itself
        comment_string = f"{base_comment}, changed from previous code {existing_code} by attendance script override run on {SCRIPT_RUN_DATE.strftime('%Y-%m-%d')}"
    else:
        comment_string = base_comment

    if not DRY_RUN and not TEST_RUN:  # a test run never writes codes either, it only changes where the decisions email goes
        create_daily_attendance(ps, school, calendar_day, stu_id, year_id, target_code_id, comment_string, log)
    else:
        print(f'WARN: Dry or test run enabled, would have created/updated day code {target_code} for student {stu_name} with student number {stu_num} for {TODAY}. Comment string: {comment_string}')
        print(f'WARN: Dry or test run enabled, would have created/updated day code {target_code} for student {stu_name} with student number {stu_num} for {TODAY}. Comment string: {comment_string}', file=log)

def get_students_with_codes(cur: any, school_id: int, codes: list) -> list:
    """Get every student at a school who has at least one of the supplied meeting codes on the current TODAY date, returned as a list of (name, student number, student ID) tuples."""
    students = []
    try:
        # Oracle IN clauses need individually named bind variables rather than accepting a python list directly, so build one placeholder per code
        code_placeholders = ', '.join(f':code{i}' for i in range(len(codes)))
        bind_vars = {f'code{i}': code for i, code in enumerate(codes)}

        cur.execute(f'SELECT DISTINCT name, student_number, studentid FROM pssis_attendance_meeting \
                    WHERE schoolid = :school AND att_date = :today AND att_code IN ({code_placeholders})', school=school_id, today=TODAY, **bind_vars)
        students = cur.fetchall()
    except Exception as er:
        print(f'ERROR while finding students with codes {codes} at building {school_id}: {er}')
        print(f'ERROR while finding students with codes {codes} at building {school_id}: {er}', file=log)
    return students

def record_decision(school: int, stu_name: str, stu_num: str, issue: str) -> None:
    """Write one student that needs a human decision to the separate decisions log, which gets emailed out at the end of the run."""
    # one line per decision, laid out so the person reading the email can go straight to the student and date in PowerSchool
    print(f'{TODAY.strftime("%Y-%m-%d")} | Building {school} | {stu_name} ({stu_num}) | {issue}', file=decision_log)

def get_google_credentials() -> Credentials:
    """Load the saved Google token, refreshing it or running the browser authorization flow if needed, and return the usable credentials."""
    creds = None
    # the token file stores the user's access and refresh tokens, and is created automatically when the authorization flow completes for the first time
    if os.path.exists(GOOGLE_TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(GOOGLE_TOKEN_FILE, SCOPES)
    # if there are no (valid) credentials available, refresh them if possible, otherwise let the user log in
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(GOOGLE_CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        # save the credentials for the next run
        with open(GOOGLE_TOKEN_FILE, 'w') as token:
            token.write(creds.to_json())
    return creds

def send_decision_email() -> None:
    """Read the decisions log and email its contents to the attendance decision contact, doing nothing if no decisions were recorded this run."""
    try:
        with open(DECISION_LOG_FILE) as decision_file:
            decisions = decision_file.read().strip()
    except Exception as er:
        print(f'ERROR while reading the decisions log {DECISION_LOG_FILE}, no notification email will be sent: {er}')
        print(f'ERROR while reading the decisions log {DECISION_LOG_FILE}, no notification email will be sent: {er}', file=log)
        return

    if not decisions:  # nothing needed a human this run, so there is no reason to send anything
        print('INFO: No attendance decisions were recorded this run, no notification email needed')
        print('INFO: No attendance decisions were recorded this run, no notification email needed', file=log)
        return

    # during a test run the email goes to the test address instead of the real attendance contact
    if TEST_RUN:
        to_email = TEST_EMAIL
        if not to_email:  # a test run with no test address filled in has nowhere safe to send to, so refuse rather than fall back to the real recipient
            print('ERROR: Test run is enabled but TEST_EMAIL is blank, no notification email sent')
            print('ERROR: Test run is enabled but TEST_EMAIL is blank, no notification email sent', file=log)
            return
    else:
        to_email = ATTENDANCE_DECISION_EMAIL
        if not to_email:  # the environment variable holding the recipient is missing, so there is nobody to send it to
            print('ERROR: Attendance decisions were recorded but the ATTENDANCE_NOTIFICATIONS_EMAIL environment variable is not set, no notification email sent')
            print('ERROR: Attendance decisions were recorded but the ATTENDANCE_NOTIFICATIONS_EMAIL environment variable is not set, no notification email sent', file=log)
            return

    decision_count = len(decisions.splitlines())  # one line was written per decision, so the line count is the number of decisions
    print(f'INFO: {decision_count} attendance decision(s) recorded this run, sending a notification email to {to_email}')
    print(f'INFO: {decision_count} attendance decision(s) recorded this run, sending a notification email to {to_email}', file=log)

    # get the HTML format for each decision so we can include them in the rich email version
    decision_items = ''
    for decision_line in decisions.splitlines():
        # escape each line so any special characters in a student name (like & or <) can't break the html layout
        decision_items = f'{decision_items}<li>{html.escape(decision_line)}</li>'

    # build the plain text body, with a short explanation above the list of decisions copied straight from the decisions log
    plain_text = (
        f'The middle school daily attendance script found {decision_count} situation(s) that need review in PowerSchool.\n'
        f'For conflicting or mixed absence codes, no daily attendance code was written, so a decision needs to be made.\n'
        f'For special day codes, the special code was still written as the daily code, but the other meeting codes that day should be checked.\n\n'
        f'Date | Building | Student (Student Number) | Issue\n'
        f'{decisions}\n'
    )
    html_content = (
        f'<p>The middle school daily attendance script found {decision_count} situation(s) that need review in PowerSchool.</p>'
        f'<p>For conflicting or mixed absence codes, <b>no daily attendance code was written, so a decision needs to be made.</b></p>'
        f'<p>For special day codes, the special code was still written as the daily code, but <u>the other meeting codes that day should be checked.</u></p>'
        f'<p>Date | Building | Student (Student Number) | Issue</p>'
        f'<ul>{decision_items}</ul>'
    )


    try:
        creds = get_google_credentials()
        service = build('gmail', 'v1', credentials=creds)  # build the Gmail API connection using the loaded credentials

        mime_message = EmailMessage()
        mime_message['To'] = to_email  # already swapped to the test email above if it's a test run
        mime_message['From'] = formataddr((FROM_NAME, FROM_ADDRESS))  # -> 'D118 Technology Department <do_not_reply@d118.org>'
        subject_prefix = '[TEST] ' if TEST_RUN else ''  # flag test emails in the subject so they are never mistaken for the real thing
        mime_message['Subject'] = f'{subject_prefix}{DECISION_EMAIL_SUBJECT} - {SCRIPT_RUN_DATE.strftime("%Y-%m-%d")}'
        # Set plain text as the base content, then add HTML as the preferred alternative
        mime_message.set_content(plain_text)
        mime_message.add_alternative(html_content, subtype='html')

        # the Gmail API needs the whole message as a base64url encoded string in the raw field of the request body
        encoded_message = base64.urlsafe_b64encode(mime_message.as_bytes()).decode()
        create_message = {'raw': encoded_message}
        send_result = service.users().messages().send(userId='me', body=create_message).execute()  # 'me' means the account that authorized the token
        print(f'INFO: Notification email sent to {to_email}, message ID {send_result["id"]}')
        print(f'INFO: Notification email sent to {to_email}, message ID {send_result["id"]}', file=log)
    except HttpError as er:
        print(f'ERROR: Google API error while sending the notification email: {er}')
        print(f'ERROR: Google API error while sending the notification email: {er}', file=log)
    except Exception as er:
        print(f'ERROR while sending the notification email: {er}')
        print(f'ERROR while sending the notification email: {er}', file=log)

def process_absences_by_minutes(ps: any, cur: any, daily_code_ids: dict, calendar_day: int, year_id: int, school: int, bell_schedule_id: int, cycle_day_letter: str) -> set[int]:
    """Process every student with any absence code, deciding their daily code from their minutes present, and return the set of student IDs that should keep whatever daily code they now have."""
    handled_students = set()  # studentids that either got a daily code or were deliberately left alone, so the present override pass doesn't undo the result

    # flatten every absence code from every absence type into one list, so all the candidate students can be found in a single query
    all_absence_codes = []
    for type_info in ABSENCE_TYPES.values():  # each value is the sub-dict for one absence type, holding its period codes and its daily codes
        for period_code in type_info['period_codes']:  # walk that type's meeting codes and add each one to the combined list
            all_absence_codes.append(period_code)

    print(f'INFO: Processing minute-based absences for building {school} for {TODAY}')
    print(f'INFO: Processing minute-based absences for building {school} for {TODAY}', file=log)

    students = get_students_with_codes(cur, school, all_absence_codes)
    print(f'INFO: Found {len(students)} student(s) with at least one absence code at building {school} on {TODAY}')
    print(f'INFO: Found {len(students)} student(s) with at least one absence code at building {school} on {TODAY}', file=log)

    for student in students:
        stu_name = student[0]
        stu_num = str(int(student[1]))
        stu_id = student[2]

        day = build_student_day(cur, stu_id, stu_num, school, bell_schedule_id, cycle_day_letter)
        if day is None:  # no schedule found, already logged inside build_student_day
            continue

        if day['special_codes']:  # special day codes override everything, so leave these students entirely to the special day code pass
            print(f'DBUG: Student {stu_name} with student number {stu_num} has special code(s) {day["special_codes"]}, leaving them to the special day code pass')
            print(f'DBUG: Student {stu_name} with student number {stu_num} has special code(s) {day["special_codes"]}, leaving them to the special day code pass', file=log)
            continue

        if day['code_conflicts']:  # two sections disagreed on the absence code somewhere in their day, so a human needs to decide before any daily code is written
            for conflict in day['code_conflicts']:
                print(f'WARN: Student {stu_name} with student number {stu_num} has conflicting absence codes {conflict["codes"]} in period {conflict["period_number"]}, no daily code written')
                print(f'WARN: Student {stu_name} with student number {stu_num} has conflicting absence codes {conflict["codes"]} in period {conflict["period_number"]}, no daily code written', file=log)
                record_decision(school, stu_name, stu_num, f'Conflicting absence codes {", ".join(conflict["codes"])} in period {conflict["period_number"]}')  # add to the decisions log that gets emailed at the end
            handled_students.add(stu_id)  # protect them from the present override pass, since any existing code may have been a deliberate human decision
            continue

        print(f'DBUG: Student {stu_name} with student number {stu_num} was present {day["present_minutes"]} of {day["total_minutes"]} scheduled minutes, absences by type: {day["absent_minutes"]}')
        print(f'DBUG: Student {stu_name} with student number {stu_num} was present {day["present_minutes"]} of {day["total_minutes"]} scheduled minutes, absences by type: {day["absent_minutes"]}', file=log)

        if day['total_minutes'] < FULLDAY_CREDIT_MIN_MINUTES:  # their whole schedule is shorter than a full day of credit, so they can never accumulate enough minutes to avoid a code
            print(f'WARN: Student {stu_name} with student number {stu_num} only has {day["total_minutes"]} scheduled minutes, which is below the full-day credit threshold of {FULLDAY_CREDIT_MIN_MINUTES}, so they will always receive a daily code')
            print(f'WARN: Student {stu_name} with student number {stu_num} only has {day["total_minutes"]} scheduled minutes, which is below the full-day credit threshold of {FULLDAY_CREDIT_MIN_MINUTES}, so they will always receive a daily code', file=log)

        if day['present_minutes'] >= FULLDAY_CREDIT_MIN_MINUTES:  # present long enough to earn a full day of credit, so no daily absence code is warranted
            print(f'DBUG: Student {stu_name} with student number {stu_num} was present for {day["present_minutes"]} minutes which earns a full day of credit at {FULLDAY_CREDIT_MIN_MINUTES} minutes or more, no daily code needed')
            print(f'DBUG: Student {stu_name} with student number {stu_num} was present for {day["present_minutes"]} minutes which earns a full day of credit at {FULLDAY_CREDIT_MIN_MINUTES} minutes or more, no daily code needed', file=log)
            continue

        # work out which absence types actually contributed minutes, since a day made up of more than one type cannot be automatically resolved into a single daily code
        types_with_minutes = []
        for abs_type, minutes in day['absent_minutes'].items():
            if minutes > 0:
                types_with_minutes.append(abs_type)

        if len(types_with_minutes) > 1:  # mixed absence types, so a human has to decide which daily code is appropriate
            minute_summary = ', '.join(f'{day["absent_minutes"][abs_type]} minutes {abs_type}' for abs_type in types_with_minutes)
            print(f'WARN: Student {stu_name} with student number {stu_num} has multiple absence types today ({minute_summary}) and needs a manual decision, no daily code written')
            print(f'WARN: Student {stu_name} with student number {stu_num} has multiple absence types today ({minute_summary}) and needs a manual decision, no daily code written', file=log)
            record_decision(school, stu_name, stu_num, f'Multiple absence types in one day ({minute_summary}), present {day["present_minutes"]} of {day["total_minutes"]} minutes. Needs a final decision of daily code')  # add to the decisions log that gets emailed at the end
            handled_students.add(stu_id)  # protect them from the present override pass, since any existing code was a deliberate human decision
            continue

        if not types_with_minutes:  # they turned up in the candidate query but no absence minutes were counted, which usually means their absence was in an ADA excluded class
            print(f'WARN: Student {stu_name} with student number {stu_num} had an absence code but no counted absence minutes, likely in an ADA excluded class, no daily code written')
            print(f'WARN: Student {stu_name} with student number {stu_num} had an absence code but no counted absence minutes, likely in an ADA excluded class, no daily code written', file=log)
            continue

        abs_type = types_with_minutes[0]
        if day['present_minutes'] >= HALFDAY_CREDIT_MIN_MINUTES:  # present enough to earn a half day of credit, so a half-day absence
            target_code = ABSENCE_TYPES[abs_type]['halfday_code']
            base_comment = f"Auto-generated from {day['present_minutes']} minutes present of {day['total_minutes']} scheduled, which earns a half day of credit at {HALFDAY_CREDIT_MIN_MINUTES} minutes or more and results in a half-day {abs_type} absence"
        else:  # below the half-day credit threshold, so a full-day absence
            target_code = ABSENCE_TYPES[abs_type]['fullday_code']
            base_comment = f"Auto-generated from {day['present_minutes']} minutes present of {day['total_minutes']} scheduled, which is below the half-day credit threshold of {HALFDAY_CREDIT_MIN_MINUTES} minutes and results in a full-day {abs_type} absence"

        print(f'INFO: Student {stu_name} with student number {stu_num} qualifies for daily code {target_code} with {day["present_minutes"]} minutes present')
        print(f'INFO: Student {stu_name} with student number {stu_num} qualifies for daily code {target_code} with {day["present_minutes"]} minutes present', file=log)
        apply_daily_code(ps, cur, stu_name, stu_num, stu_id, target_code, daily_code_ids[target_code], base_comment, calendar_day, year_id, school)
        handled_students.add(stu_id)

    return handled_students

def process_special_day_codes(ps: any, cur: any, calendar_day: int, year_id: int, school: int, bell_schedule_id: int, cycle_day_letter: str) -> set[int]:
    """Process the special codes that override the whole day, writing the matching daily code for any student who has even one of them and warning when the code does not cover their entire schedule."""
    handled_students = set()  # studentids that had at least one special code today, a single occurrence is this code's threshold
    print(f'INFO: Processing special day codes for building {school} for {TODAY}')
    print(f'INFO: Processing special day codes for building {school} for {TODAY}', file=log)

    for special_code in SPECIAL_ONLY_DAY_CODES:
        special_code_id = get_attendance_code_id(cur, school, special_code)  # look up once per code, not per student, since it is the same ID for everyone
        if special_code_id is None:
            print(f'ERROR: Could not resolve attendance code ID for special code {special_code} at building {school}, skipping this code for {TODAY}')
            print(f'ERROR: Could not resolve attendance code ID for special code {special_code} at building {school}, skipping this code for {TODAY}', file=log)
            continue

        students = get_students_with_codes(cur, school, [special_code])
        for student in students:
            stu_name = student[0]
            stu_num = str(int(student[1]))
            stu_id = student[2]
            handled_students.add(stu_id)

            # count how many of their scheduled periods actually carry this special code, since these codes are supposed to cover the entire day
            periods = get_student_schedule(cur, stu_id, stu_num, school, bell_schedule_id, cycle_day_letter)
            period_codes = get_student_meeting_codes(cur, stu_id, stu_num, school)
            matching_periods = 0  # periods where at least one section carries this special code
            other_codes = set()  # any codes in their day that conflict with the special code
            for period in periods:
                period_has_special = False
                for section in period['sections']:
                    meeting_code = period_codes.get((section['ccid'], section['periodid']))  # the code for this section, or None if attendance was never taken
                    if meeting_code == special_code:
                        period_has_special = True
                    elif meeting_code is not None:  # anything that isn't the special code or an empty section is a conflict worth reporting
                        other_codes.add(meeting_code)
                if period_has_special:
                    matching_periods = matching_periods + 1

            if periods and matching_periods < len(periods):  # the special code does not cover their whole day, which should not normally happen
                print(f'WARN: Student {stu_name} with student number {stu_num} has special code {special_code} in only {matching_periods} of their {len(periods)} scheduled periods')
                print(f'WARN: Student {stu_name} with student number {stu_num} has special code {special_code} in only {matching_periods} of their {len(periods)} scheduled periods', file=log)
                if other_codes:  # conflicting codes are the more serious case, since somebody entered something that contradicts the special code
                    print(f'ERROR: Student {stu_name} with student number {stu_num} also has other codes today besides special code {special_code}: {other_codes}')
                    print(f'ERROR: Student {stu_name} with student number {stu_num} also has other codes today besides special code {special_code}: {other_codes}', file=log)
                    other_code_list = ', '.join(sorted(other_codes))  # sorted and joined so the email reads cleanly instead of showing a python set
                    record_decision(school, stu_name, stu_num, f'Special day code {special_code} written, but also has other meeting codes {other_code_list}. Verify special absence and remove other codes')  # add to the decisions log that gets emailed at the end

            base_comment = f"Auto-generated from presence of meeting code {special_code} which overrides any other attendance meeting codes for the day"
            apply_daily_code(ps, cur, stu_name, stu_num, stu_id, special_code, special_code_id, base_comment, calendar_day, year_id, school)

    return handled_students

def process_elearning_by_minutes(ps: any, cur: any, elearning_code_id: int, calendar_day: int, year_id: int, school: int, bell_schedule_id: int, cycle_day_letter: str) -> set[int]:
    """Process students with e-learning codes, which work in reverse of absences - enough e-learning minutes earns the full-day e-learning code, and a partial amount earns the same code with a half-day note."""
    handled_students = set()
    print(f'INFO: Processing minute-based e-learning attendance for building {school} for {TODAY}')
    print(f'INFO: Processing minute-based e-learning attendance for building {school} for {TODAY}', file=log)

    students = get_students_with_codes(cur, school, ELEARNING_PERIOD_CODES)
    for student in students:
        stu_name = student[0]
        stu_num = str(int(student[1]))
        stu_id = student[2]

        day = build_student_day(cur, stu_id, stu_num, school, bell_schedule_id, cycle_day_letter)
        if day is None:
            continue

        elearning_minutes = day['elearning_minutes']
        print(f'DBUG: Student {stu_name} with student number {stu_num} has {elearning_minutes} e-learning minutes of {day["total_minutes"]} scheduled')
        print(f'DBUG: Student {stu_name} with student number {stu_num} has {elearning_minutes} e-learning minutes of {day["total_minutes"]} scheduled', file=log)

        if elearning_minutes >= FULLDAY_CREDIT_MIN_MINUTES:  # enough e-learning minutes to count as a full day of e-learning attendance
            base_comment = f"E-Learning full-day present code auto-generated from {elearning_minutes} e-learning minutes of {day['total_minutes']} scheduled, which earns a full day of credit at {FULLDAY_CREDIT_MIN_MINUTES} minutes or more"
        elif elearning_minutes >= HALFDAY_CREDIT_MIN_MINUTES:  # a partial e-learning day, which still gets the e-learning code but with a note explaining it was only half
            base_comment = f"E-Learning half-day code auto-generated from {elearning_minutes} e-learning minutes of {day['total_minutes']} scheduled, which only earns a half day of e-learning credit"
        else:  # not enough e-learning minutes to earn the code, their absence will be caught by the absence processing instead
            print(f'DBUG: Student {stu_name} with student number {stu_num} only has {elearning_minutes} e-learning minutes, not enough for an e-learning day code')
            print(f'DBUG: Student {stu_name} with student number {stu_num} only has {elearning_minutes} e-learning minutes, not enough for an e-learning day code', file=log)
            continue

        print(f'INFO: Student {stu_name} with student number {stu_num} qualifies for the e-learning day code with {elearning_minutes} minutes')
        print(f'INFO: Student {stu_name} with student number {stu_num} qualifies for the e-learning day code with {elearning_minutes} minutes', file=log)
        apply_daily_code(ps, cur, stu_name, stu_num, stu_id, ELEARNING_FULLDAY_PRESENT_CODE, elearning_code_id, base_comment, calendar_day, year_id, school)
        handled_students.add(stu_id)

    return handled_students

def process_present_overrides(ps: any, cur: any, handled_students: set[int], override_code_id: int, calendar_day: int, year_id: int, school: int) -> None:
    """Correct students still holding a managed daily code who were not handled by any of the passes above, meaning their meeting attendance no longer justifies the code they have."""
    print(f'INFO: Processing present override corrections for building {school} for {TODAY}')
    print(f'INFO: Processing present override corrections for building {school} for {TODAY}', file=log)
    try:
        # Oracle IN clauses need individually named bind variables rather than accepting a python list directly, so build one placeholder per code we care about
        code_placeholders = ', '.join(f':code{i}' for i in range(len(ADMIN_OVERRIDE_CHECK_CODES)))
        bind_vars = {f'code{i}': code for i, code in enumerate(ADMIN_OVERRIDE_CHECK_CODES)}

        cur.execute(f'SELECT name, student_number, studentid, att_code FROM pssis_attendance_daily \
                    WHERE schoolid = :school AND att_date = :today AND att_code IN ({code_placeholders})', school=school, today=TODAY, **bind_vars)
        existing_coded_students = cur.fetchall()

        for row in existing_coded_students:
            stu_name = row[0]
            stu_num = str(int(row[1]))
            stu_id = row[2]
            existing_code = row[3]

            if stu_id in handled_students:  # this student was processed above, so whatever code they have is correct or was deliberately left alone
                continue

            if existing_code == ADMIN_PRESENT_OVERRIDE_CODE:  # already has the present override code, no need to do anything
                print(f'DBUG: Student {stu_name} with student number {stu_num} already has the present override code of {ADMIN_PRESENT_OVERRIDE_CODE}, skipping update')
                print(f'DBUG: Student {stu_name} with student number {stu_num} already has the present override code of {ADMIN_PRESENT_OVERRIDE_CODE}, skipping update', file=log)
                continue

            print(f'INFO: Student {stu_name} with student number {stu_num} has code {existing_code} but no longer has the meeting attendance to justify it, correcting to {ADMIN_PRESENT_OVERRIDE_CODE}')
            print(f'INFO: Student {stu_name} with student number {stu_num} has code {existing_code} but no longer has the meeting attendance to justify it, correcting to {ADMIN_PRESENT_OVERRIDE_CODE}', file=log)
            base_comment = f"Auto-corrected by attendance script override pass on {SCRIPT_RUN_DATE.strftime('%Y-%m-%d')}, previous code of {existing_code} is no longer supported by the meeting attendance minutes for {TODAY.strftime('%Y-%m-%d')}"
            apply_daily_code(ps, cur, stu_name, stu_num, stu_id, ADMIN_PRESENT_OVERRIDE_CODE, override_code_id, base_comment, calendar_day, year_id, school)
    except Exception as er:
        print(f'ERROR while processing present overrides for building {school} for {TODAY}: {er}')
        print(f'ERROR while processing present overrides for building {school} for {TODAY}: {er}', file=log)

if __name__ == '__main__':
    # the decisions log is opened alongside the main log and rewritten every run, so it only ever holds this run's decisions
    with open('MiddleSchoolAttConversionLog.txt', 'w') as log, open(DECISION_LOG_FILE, 'w') as decision_log:
        startTime = datetime.datetime.now()
        startTime = startTime.strftime('%H:%M:%S')
        print(f'Execution started at {startTime}')
        print(f'Execution started at {startTime}', file=log)
        print(f'DBUG: Will process {NUM_DAYS_BACK + 1} day(s) total, from {SCRIPT_RUN_DATE.strftime("%Y-%m-%d")} back through {(SCRIPT_RUN_DATE - datetime.timedelta(days=NUM_DAYS_BACK)).strftime("%Y-%m-%d")}')
        print(f'DBUG: Will process {NUM_DAYS_BACK + 1} day(s) total, from {SCRIPT_RUN_DATE.strftime("%Y-%m-%d")} back through {(SCRIPT_RUN_DATE - datetime.timedelta(days=NUM_DAYS_BACK)).strftime("%Y-%m-%d")}', file=log)
        print(f'DBUG: Thresholds are {HALFDAY_CREDIT_MIN_MINUTES} minutes present or more for a half day of credit, and {FULLDAY_CREDIT_MIN_MINUTES} minutes or more for a full day of credit')
        print(f'DBUG: Thresholds are {HALFDAY_CREDIT_MIN_MINUTES} minutes present or more for a half day of credit, and {FULLDAY_CREDIT_MIN_MINUTES} minutes or more for a full day of credit', file=log)

        try:
            # open a single database connection and PowerSchool API session for the entire run, reused across every day and every school processed below
            with oracledb.connect(user=DB_UN, password=DB_PW, dsn=DB_CS) as con:
                with con.cursor() as cur:
                    print('INFO: Database connection established')
                    print('INFO: Database connection established', file=log)
                    ps = acme_powerschool.api(API_URL, client_id=D118_API_ID, client_secret=D118_API_SECRET)  # start the single PowerSchool API session for the whole run

                    # loop backwards from today through NUM_DAYS_BACK prior days, reprocessing each one so corrections made to meeting attendance after the fact get picked up
                    for days_back in range(NUM_DAYS_BACK + 1):
                        TODAY = SCRIPT_RUN_DATE - datetime.timedelta(days=days_back)  # move the processing date backwards one day at a time from today
                        print(f'INFO: Now processing attendance date {TODAY}')
                        print(f'INFO: Now processing attendance date {TODAY}', file=log)

                        if TODAY.weekday() == 5 or TODAY.weekday() == 6:  # skip weekends entirely since there is no meeting attendance on those days
                            print(f'INFO: {TODAY} is a weekend, skipping processing of the day')
                            print(f'INFO: {TODAY} is a weekend, skipping processing of the day', file=log)
                            continue

                        for school in SCHOOL_IDS:
                            print(f'INFO: Processing attendance at building {school} for {TODAY}')
                            print(f'INFO: Processing attendance at building {school} for {TODAY}', file=log)
                            try:
                                # the calendar day may not exist for non-attendance days like holiday/summer breaks, which can fall within the lookback window - skip this building/date rather than treating it as fatal
                                calendar_info = get_calendar_day_info(cur, school)
                                if calendar_info is None:
                                    print(f'ERROR: No usable calendar day found for building {school} on {TODAY}, likely a non-attendance day, skipping')
                                    print(f'ERROR: No usable calendar day found for building {school} on {TODAY}, likely a non-attendance day, skipping', file=log)
                                    continue
                                calendar_day, bell_schedule_id, cycle_day_letter = calendar_info

                                year_id = get_year_id(cur, school)
                                if year_id is None:
                                    print(f'ERROR: No active school year found for building {school} on {TODAY}, skipping')
                                    print(f'ERROR: No active school year found for building {school} on {TODAY}, skipping', file=log)
                                    continue

                                # resolve the daily attendance code IDs for every absence type, plus e-learning and the present override, freshly each time since the applicable term/year can differ by date
                                daily_code_ids = {}
                                for type_info in ABSENCE_TYPES.values():
                                    daily_code_ids[type_info['fullday_code']] = get_attendance_code_id(cur, school, type_info['fullday_code'])
                                    daily_code_ids[type_info['halfday_code']] = get_attendance_code_id(cur, school, type_info['halfday_code'])
                                elearning_code_id = get_attendance_code_id(cur, school, ELEARNING_FULLDAY_PRESENT_CODE)
                                override_code_id = get_attendance_code_id(cur, school, ADMIN_PRESENT_OVERRIDE_CODE)

                                # check to make sure all the codes we need for this school/date were resolved, if any are None then skip this building/date rather than risk writing bad data
                                if None in [*daily_code_ids.values(), elearning_code_id, override_code_id]:
                                    print(f'ERROR: Could not resolve one or more attendance codes for building {school} on {TODAY}, skipping this building/date')
                                    print(f'ERROR: Could not resolve one or more attendance codes for building {school} on {TODAY}, skipping this building/date', file=log)
                                    continue

                                # process in reverse-priority order so that with OVERRIDE_EXISTING_DAYCODE enabled, later passes correctly overwrite earlier ones:
                                # minute-based absences first, then special day codes, then e-learning last since a present code should win over an absence code
                                handled_students = set()  # running set of studentids whose daily code has been decided today at this building, used by the present override pass below
                                handled_students |= process_absences_by_minutes(ps, cur, daily_code_ids, calendar_day, year_id, school, bell_schedule_id, cycle_day_letter)
                                handled_students |= process_special_day_codes(ps, cur, calendar_day, year_id, school, bell_schedule_id, cycle_day_letter)
                                handled_students |= process_elearning_by_minutes(ps, cur, elearning_code_id, calendar_day, year_id, school, bell_schedule_id, cycle_day_letter)

                                # final pass for the day: catch anyone still coded with a managed code who was not handled above, and correct them back to present
                                if OVERRIDE_EXISTING_DAYCODE:
                                    process_present_overrides(ps, cur, handled_students, override_code_id, calendar_day, year_id, school)

                            except Exception as er:
                                print(f'ERROR while processing building {school} for {TODAY}: {er}')
                                print(f'ERROR while processing building {school} for {TODAY}: {er}', file=log)
                                continue  # move on to the next school/day rather than aborting the whole multi-day run over one bad building/date

        except Exception as er:
            print(f'ERROR while connecting to database: {er}')
            print(f'ERROR while connecting to database: {er}', file=log)
            exit(1)

        # push everything written to the decisions log out to disk so it can be read back, then email it if anything needs a decision
        decision_log.flush()
        send_decision_email()

        endTime = datetime.datetime.now()
        endTime = endTime.strftime('%H:%M:%S')
        print(f'Execution ended at {endTime}')
        print(f'Execution ended at {endTime}', file=log)