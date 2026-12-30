
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Investment Calculator | HousePrice AI</title>

<style>
* {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
}

body {
    font-family: Arial, sans-serif;
    background: #061a38;
    color: white;
    min-height: 100vh;
    padding: 35px 18px;
}

.container {
    max-width: 850px;
    margin: 35px auto;
    background: #0b2852;
    padding: 35px;
    border: 1px solid #29466d;
    border-radius: 16px;
}

h1 {
    color: #ffc928;
    margin-bottom: 12px;
}

.subtitle {
    color: #cbd5e1;
    margin-bottom: 30px;
    line-height: 1.6;
}

label {
    display: block;
    margin: 18px 0 8px;
    font-weight: bold;
}

input {
    width: 100%;
    padding: 14px;
    border-radius: 8px;
    border: 1px solid #526987;
    background: #061a38;
    color: white;
    font-size: 16px;
}

button, .back {
    display: inline-block;
    margin-top: 22px;
    padding: 13px 22px;
    border: none;
    border-radius: 8px;
    background: #ffc928;
    color: #061a38;
    font-weight: bold;
    text-decoration: none;
    cursor: pointer;
}

.result {
    margin-top: 30px;
    padding: 25px;
    background: #061a38;
    border: 1px solid #ffc928;
    border-radius: 12px;
}

.result h2 {
    color: #ffc928;
    margin-bottom: 18px;
}

.result p {
    margin: 12px 0;
    font-size: 17px;
}

.error {
    color: #ffaaaa;
    margin-top: 15px;
}

.note {
    color: #cbd5e1;
    margin-top: 20px;
    font-size: 13px;
    line-height: 1.6;
}
</style>
</head>

<body>

<div class="container">

    <h1>Property Investment Calculator</h1>

    <p class="subtitle">
        Calculate annual rental income and rental yield
        using your property price and monthly rent.
    </p>

    <form method="POST" action="{{ url_for('investment_calculator') }}">

        <label>Property Purchase Price (₹)</label>
        <input
            type="number"
            name="property_price"
            min="1"
            step="any"
            placeholder="Example: 5000000"
            required
        >

        <label>Monthly Rental Income (₹)</label>
        <input
            type="number"
            name="monthly_rent"
            min="0"
            step="any"
            placeholder="Example: 20000"
            required
        >

        <button type="submit">Calculate Rental Yield</button>

    </form>

    {% if error %}
        <p class="error">{{ error }}</p>
    {% endif %}

    {% if result %}

    <div class="result">

        <h2>Investment Calculation Result</h2>

        <p>
            Property Price:
            <strong>₹{{ "{:,.2f}".format(result.property_price) }}</strong>
        </p>

        <p>
            Monthly Rent:
            <strong>₹{{ "{:,.2f}".format(result.monthly_rent) }}</strong>
        </p>

        <p>
            Annual Rental Income:
            <strong>₹{{ "{:,.2f}".format(result.annual_rent) }}</strong>
        </p>

        <p>
            Annual Rental Yield:
            <strong>{{ "%.2f"|format(result.rental_yield) }}%</strong>
        </p>

    </div>

    {% endif %}

    <p class="note">
        Note: This calculator provides an indicative rental-yield
        calculation. It does not include maintenance, taxes,
        vacancies or other expenses.
    </p>

    <a href="{{ url_for('home') }}" class="back">
        ← Back to Dashboard
    </a>

</div>

</body>
</html>
