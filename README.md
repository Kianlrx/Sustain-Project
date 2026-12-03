# Sustain

Sustain is a Streamlit-based nutrition and food diary application that helps users manage their dietary goals through personalized nutrition tracking and intelligent meal recommendations. Users can create an account, complete onboarding, review personalized nutrition targets, log foods, and manage their profile. The platform also retrieves recipes from a curated recipe dataset and filters them based on each user's nutritional requirements, including calorie and macronutrient targets (protein, carbohydrates, and fats) as well as dietary constraints such as vegetarian, vegan, gluten-free, or other preferences. When no suitable recipe is available in the dataset, an AI-powered agent automatically generates a custom recipe tailored to the user's specific nutritional goals and dietary needs.

# Streamlit Website

You can access the latest version of the Sustain App at ``https://sustain-app.streamlit.app/``

## Requirements

- Python 3.10 or newer
- `pip`
- Internet access for USDA FoodData Central food searches

## Set up and run

Open a terminal in the project folder and create a virtual environment:

```powershell
python -m venv .venv
```

Activate it in PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks activation, use Command Prompt instead:

```bat
.venv\Scripts\activate.bat
```

Install the project dependencies:

```powershell
python -m pip install -r requirements.txt
```

Create a Supabase project or use an existing development project. In its dashboard, open **Connect**, choose **Session pooler** on port `5432`, and copy the PostgreSQL URI. Replace the entire password placeholder, including its brackets, and URL-encode any reserved characters in the password.

Create `.streamlit/secrets.toml` in the project folder:

```toml
DATABASE_URL = "postgresql://postgres.PROJECT_REF:ENCODED_PASSWORD@POOLER_HOST:5432/postgres"
```

Keep the credentials private. Git ignores this file. You can also set `DATABASE_URL` as an environment variable, which takes precedence.

Start Streamlit:

```powershell
python -m streamlit run app.py
```

Streamlit prints a local URL (usually `http://localhost:8501`) in the terminal. Open that URL in your browser. Use **Sign up** to create an account, then complete onboarding to access the Dashboard, Diary, and Settings.

To stop the app, press `Ctrl+C` in the terminal running Streamlit.

## USDA food search

The diary suggests the user's recent foods and a bundled starter catalog while they type.
The catalog uses per-100 g nutrition from the [USDA FoodData Central SR Legacy download](https://fdc.nal.usda.gov/download-datasets/).
Suggestions run in the browser without a USDA API call. Press **Search** for a full USDA lookup.

The Diary's **Search Food** action searches USDA FoodData Central. The app uses the USDA `DEMO_KEY` if no API key is configured; USDA may apply stricter rate limits to that key.

For regular use, set your own key as the `USDA_API_KEY` environment variable before launching the app:

```powershell
$env:USDA_API_KEY = "your-usda-api-key"
python -m streamlit run app.py
```

Get an API key from the [USDA FoodData Central API](https://fdc.nal.usda.gov/api-key-signup.html). Do not commit API keys to the repository.

## AI recipes

Find a Recipe uses an AI model on Groq to read cravings and to write recipes. Set `GROQ_API_KEY` as an environment variable or in `.streamlit/secrets.toml`. Without it, searches still work but no AI recipes are made.

A dataset recipe counts as a match when its calories are within 10% of the meal's budget and its protein, carbs and fat are each within 15%. Keto meals only check protein, and macros the user asks for, like high protein, are not checked. When nothing matches, the AI writes a recipe without the user asking. The **Generate Custom AI Recipe** button makes one at any time. AI recipes never use a saved allergen or break a saved diet.

Each AI recipe is then checked against USDA FoodData Central. Every ingredient is searched in USDA, the AI picks which result is the same food, and USDA's nutrition is added up by weight. The numbers always come from USDA, never from the AI. A badge shows the result. **Verified** means within 10% of the meal's calories. **Portion adjusted** means it fits if you use 75–125% of each ingredient. **Off budget** means it is further off than that. **Not verified** means USDA could not be reached or an ingredient had no match, and the AI's own estimate is shown instead.

## Data and features

- The app creates its tables in the `sustain` schema on Supabase when it starts.
- Accounts, profiles, nutrition targets, food logs, weight logs, and saved recipes are stored in Supabase. The recipe search index is a separate local SQLite database.
- `.gitignore` excludes the local database, Python cache files, virtual environment, and downloaded data.
- The Diary supports manual food entry and USDA food lookup. Barcode scanning is not currently available.
- The Diary recipe finder matches typed preferences and meal budgets using a local SQLite catalog.

## Recipe catalog

The app uses `data/recipes.db` when it exists. To build it from the prepared
`recipes_clean.parquet` and `recipes_scaled.parquet` files, put both in `data/` and run:

```powershell
python -m services.recipe_search
```

If you only have the original `recipes.parquet`, place it in `data/` and run
`python -m services.food_data` first. With no local source file, that command fetches
the recipe data from Kaggle.

For shared installations, upload the finished `recipes.db` or a gzip-compressed
`recipes.db.gz` to Supabase Storage. Set `RECIPE_DATABASE_URL` to its HTTPS download
URL in the environment or `.streamlit/secrets.toml`. The first recipe search downloads
and validates the file, then caches it in `data/recipes.db` for subsequent searches.
To use a newer catalog, set the new download URL and remove the previous local copy
after stopping the app.

## Deployment

The app is deployed on Streamlit Community Cloud from the `main` branch at https://sustain-app.streamlit.app/ and updates automatically when `main` changes. Its keys are stored in the app's **Settings → Secrets**, never in the code. To run the app locally, put the same keys in `.streamlit/secrets.toml`, which is in `.gitignore`:

```toml
DATABASE_URL = "postgresql://..."     # Supabase connection string
GROQ_API_KEY = "..."                  # AI cravings and recipes
USDA_API_KEY = "..."                  # USDA FoodData Central
RECIPE_DATABASE_URL = "https://..."   # recipe catalog in Supabase Storage
```

## Run tests

With the virtual environment activated, run:

```powershell
python -m unittest discover -s tests -v
```
