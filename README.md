# Vital Lens: A ML-Driven Clinical Application For Cardiac Analysis
A full-stack application for predicting procedure outcomes and heart disease. The project includes FastAPI services, PostgreSQL storage, a React/Vite frontend, and several trained machine-learning models.

## Features

- Catheter ablation outcome prediction using supervised and unsupervised ML models
- Cardiovascular disease prediction using XGBoost
- Custom cardiac model training using XGBoost

## Project Structure

```text
backend/
  app/
    routers/       FastAPI API endpoints
    services/      Models, parsing, training, accounts, and storage
  migrations/      Database migration environment
  tests/           Backend pytest suite
frontend/
  src/
    account/       Account-related state and components
    api/           API request functions
    components/    Reusable interface components
    config/        Model and catheter configuration
    data/          Static frontend data
    pages/         Application pages
    types/         TypeScript type definitions
  docs/            Frontend documentation
ablation_classification/
  data.csv         Catheter ablation data from Cleveland Clinic
  test_data.csv    Entry of ablation data to test features on website
  models/          Joblib file of trained models
  updated_models/  Finalized ML training code
  testing/         Experimental ML training code
cardiodisease_detection/
  XGboost.py       Finalized ML training code
  models/          Joblib file of trained model
```
  
## Contributors
Frontend - Lucas Qiu  
Backend - Devak Pardasani  
ML - Jason Lai  
ML - Christopher Paonessa  