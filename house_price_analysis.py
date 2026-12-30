import pandas as pd
data = pd.read_csv("train.csv")
print(data.head())
print("\nDataset Information:")
print(data.info())
print("\nDataset Shape:")
print(data.shape)
print("\nMissing Values:")
print(data.isnull().sum())
print("\nTotal Rows:", data.shape[0])
print("Total Columns:", data.shape[1])
print("\nColumns with Missing Values:")
missing = data.isnull().sum()
print(missing[missing > 0])
print("Total Rows:", data.shape[0])
print("Total Columns:", data.shape[1])
# Separate numerical and categorical columns
num_cols = data.select_dtypes(include=['number']).columns
cat_cols = data.select_dtypes(include=['object']).columns
for col in num_cols:
    data[col] = data[col].fillna(data[col].median())
for col in cat_cols:
    data[col] = data[col].fillna(data[col].mode()[0])
print("\nMissing Values After Cleaning:")
print(data.isnull().sum().sum())
print("\nHouse Price Analysis")
print("Average Price:", data["SalePrice"].mean())
print("Minimum Price:", data["SalePrice"].min())
print("Maximum Price:", data["SalePrice"].max())
import matplotlib.pyplot as plt
plt.figure(figsize=(8, 5))
plt.hist(data["SalePrice"], bins=30)
plt.title("House Price Distribution")
plt.xlabel("House Price")
plt.ylabel("Number of Houses")
plt.show()
top_houses = data.nlargest(10, "SalePrice")
print("\nTop 10 Expensive Houses:")
print(top_houses[["Id", "SalePrice"]])
plt.figure(figsize=(10, 5))
plt.bar(top_houses["Id"].astype(str), top_houses["SalePrice"])
plt.title("Top 10 Expensive Houses")
plt.xlabel("House ID")
plt.ylabel("Sale Price")
plt.xticks(rotation=45)
plt.show()
# Machine Learning - Data Preparation

X = data.drop(["SalePrice", "Id"], axis=1)
y = data["SalePrice"]

# Convert text columns into numerical values
X = pd.get_dummies(X, drop_first=True)
print("\nFeatures Shape:", X.shape)
print("Target Shape:", y.shape)
from sklearn.model_selection import train_test_split
X_train, X_test, y_train, y_test = train_test_split(
    X, y, test_size=0.2, random_state=42
)
print("\nTraining Data:", X_train.shape)
print("Testing Data:", X_test.shape)
from sklearn.ensemble import RandomForestRegressor

# Create the model
model = RandomForestRegressor(n_estimators=100, random_state=42)

# Train the model
model.fit(X_train, y_train)

print("\nModel Training Completed Successfully!")
from sklearn.metrics import mean_absolute_error, r2_score

# Predict house prices
y_pred = model.predict(X_test)

# Evaluate model
mae = mean_absolute_error(y_test, y_pred)
accuracy = r2_score(y_test, y_pred) * 100

print("\nModel Evaluation")
print("Mean Absolute Error:", round(mae, 2))
print("R2 Score:", round(accuracy, 2), "%")
plt.figure(figsize=(8, 5))

plt.scatter(y_test, y_pred)
plt.xlabel("Actual House Price")
plt.ylabel("Predicted House Price")
plt.title("Actual vs Predicted House Prices")

plt.show()
# Predict a sample house price

sample_house = X_test.iloc[[0]]

predicted_price = model.predict(sample_house)

print("\nSample House Price Prediction:")
print("Predicted House Price: $", round(predicted_price[0], 2))
print("Actual House Price: $", y_test.iloc[0])
results = pd.DataFrame({
    "Actual Price": y_test.values,
    "Predicted Price": y_pred
})

results.to_csv("house_price_predictions.csv", index=False)

print("Prediction results saved successfully!")
import joblib

# Save trained model
joblib.dump(model, "house_price_model.pkl")

# Save feature columns
joblib.dump(X.columns.tolist(), "model_columns.pkl")

print("Machine Learning Model Saved Successfully!")