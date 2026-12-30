# HOUSE PRICE ANALYSIS AND PREDICTION

## 1. Project Overview
House Price Analysis is a machine-learning-based web application that analyzes housing data and predicts estimated property prices.

The project uses the Ames Housing dataset and a Random Forest Regression model.

## 2. Technologies Used
- Python
- Flask
- Pandas
- NumPy
- Scikit-learn
- Joblib
- HTML and CSS
- Machine Learning

## 3. Dataset
- Dataset: Ames Housing
- Training records: 1,460
- Predictor variables: 79
- Target variable: SalePrice

## 4. Machine Learning Model
Algorithm: Random Forest Regressor

- Number of trees: 300
- R² Score: 89.37%
- Mean Absolute Error: ₹15,55,618 (approx.)

These evaluation metrics are based on a held-out test dataset.

## 5. Main Features
- Housing dataset analysis
- Property price distribution
- Dataset insights
- Model performance evaluation
- House price prediction
- Indian Rupee display

## 6. How to Run the Project

Install the required libraries:

pip install -r requirements.txt

Start the Flask application:

python app.py

Open the browser:

http://127.0.0.1:5000

## 7. Prediction Inputs
- Living area (square feet)
- Number of bedrooms
- Number of full bathrooms

The remaining model features are filled using typical values from the training dataset.

## 8. Currency Conversion
The predicted USD amount is converted using a fixed demonstration rate:

1 USD = ₹90

This is not a live exchange rate.

## 9. Project Disclaimer
This is an academic demonstration project. The dataset represents properties in Ames, Iowa, USA. Predictions are not actual Indian property market valuations.

## 10. Developed Using
Python, Flask, Pandas, Scikit-learn and Random Forest Regression.