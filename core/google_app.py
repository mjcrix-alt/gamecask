"""GameCask's own Google app, so the Google sign-in page says GameCask.

Google treats a desktop app's secret as public: anyone could read it from the app, so it
is not a password. It only identifies GameCask to Google. Each person still signs in with
their own account, and GameCask can only see files it creates in their Drive.
"""

CLIENT_ID = "669518736063-kmmoecdo5udsu123if4t83rtk13g1pi8.apps.googleusercontent.com"
CLIENT_SECRET = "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"
